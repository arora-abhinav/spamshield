from fastapi import FastAPI, Body, Path, Request, status, Depends, HTTPException
from pydantic import BaseModel
import classifier_model
from datetime import datetime
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from typing import Optional, Literal
from contextlib import asynccontextmanager
import os
import threading
import auth
import ingest_queue
import semantic_cache
from rate_limiter import limiter
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

#sql alchemy to make edits to the database
from sqlalchemy import text
from database import engine


#Default parameter to see if the user allows to store the messages from spam classification
#In feedback
opt_in = False
#Connecting to spamshiled via connection string
#os.getenv("DATABASE_URL") is specifically for Railway
connection_string = os.getenv("CONNECTION_STRING") or os.getenv("DATABASE_URL")



@asynccontextmanager
async def lifespan(app):
    #Load the embedding model in the background so startup (and Railway's health check) isn't blocked
    threading.Thread(target=semantic_cache.warm_up, daemon=True).start()
    yield

app = FastAPI(lifespan=lifespan)
#For reporting misclassified messages
class FeedbackMessage(BaseModel):
    prediction_id: int
    actual: Literal["spam", "ham"]
    #We do NOT want to store missclassified
    message: Optional[str] = None


#Used to include the authorization functions that are now in a separate file
app.include_router(auth.router)

#Middleware: Sits between the Router and the user (Changes headers, authentications, checks for valid requests)
app.add_middleware(
    CORSMiddleware,
    allow_origins = ['*'],
    allow_methods = ['*'],
    allow_headers = ['*']
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

#New endpoint to allow users to opt into sharing spam messages or not (no need to store ham messages
#unless specified)
@app.post("/allow_messages/{opt_in}")
@limiter.limit("10/hour")
def allow_message_tracking(request: Request, opt_in:bool, device_id = Depends(auth.verify_token("access"))):
    with engine.connect() as connection:
        #One consent row per device (UNIQUE constraint) — update it instead of piling up new rows
        #opted_in_at marks the start of the current opt-in period; only feedback given after it may be stored
        connection.execute(text("""INSERT INTO consent(opt_in, device_id, opted_in_at)
        VALUES(:opt_in, :device_id, CASE WHEN :opt_in THEN CURRENT_TIMESTAMP END)
        ON CONFLICT (device_id) DO UPDATE SET
            opt_in = EXCLUDED.opt_in,
            opted_in_at = CASE WHEN EXCLUDED.opt_in AND NOT consent.opt_in THEN CURRENT_TIMESTAMP
                               ELSE consent.opted_in_at END"""), 
        {
            "device_id": device_id,
            "opt_in": opt_in
        })
        connection.commit()
        return {"Opted in": opt_in}

@app.delete("/opt_out")
@limiter.limit("5/hour")
def opt_out_message_tracking(request: Request, device_id = Depends(auth.verify_token("access"))):
    with engine.connect() as connection:
        consent_status = connection.execute(text("""SELECT opt_in FROM consent WHERE 
        device_id = :device_id"""), {"device_id" : device_id}).scalar()

        if consent_status:
            connection.execute(text("UPDATE consent SET opt_in = FALSE WHERE device_id = :device_id"), {
                "device_id": device_id
            })
        else:
            return {"Result": "Already opted out"}
        connection.commit()
    
    return {"Result": "Opted out of future messages being stored"}

#Separate endpoint that allows users to delete stored spam data
@app.delete("/delete_stored_spam")
@limiter.limit("5/hour")
def delete_spam(request: Request, device_id = Depends(auth.verify_token("access"))):
    row_count = 0
    with engine.connect() as connection:
        result = connection.execute(text("""
            UPDATE feedback SET message = NULL
            WHERE prediction_id IN (
                SELECT id FROM prediction WHERE device_id = :device_id)
            AND message IS NOT NULL"""), {"device_id": device_id})
        #Only spam messages are stored on the user's consent so message has to be not null
        row_count = result.rowcount
        #Messages still waiting in the Redis ingest queue were given before this moment;
        #the worker checks this marker and drops them instead of storing them
        connection.execute(text("""UPDATE consent SET data_deleted_at = CURRENT_TIMESTAMP
            WHERE device_id = :device_id"""), {"device_id": device_id})
        connection.commit()

    if row_count > 0:
        return {"Result": "Deleted stored spam data."}
    return {"Result": "No data to delete"}

#Semantic cache first (near-duplicates of known spam, same model version), classifier for the rest.
#Returns one result dict per message, in order
def classify(messages):
    cached = semantic_cache.lookup_many(messages)
    results = []
    for message, hit in zip(messages, cached):
        if hit is not None:
            results.append({**hit, "Source": "semantic_cache"})
        else:
            result = classifier_model.predict_one(message)
            result["Model Version"] = classifier_model.MODEL_VERSION
            result["Source"] = "model"
            results.append(result)
    return results

#HTTP endpoint to make a single prediction
@app.post("/predict")
@limiter.limit("60/hour")
def predict_one(request: Request, message:str = Body(description="Single message as input into the model. Prediction will be ham or spam. Useful for new incoming messages"), device_id = Depends(auth.verify_token("access"))):
    with engine.connect() as connection:
        data = classify([message])[0]
        prediction = data["Classification"]
        score = data["Confidence"]
        #Not using formatted strings to prevent sql injections (protection against malicious input)
        prediction_id = connection.execute(text(""" 
        INSERT INTO prediction(device_id, confidence, classification) 
        VALUES(:device_id, :confidence, :classification) RETURNING id"""), {
            "device_id": device_id,
            "confidence": score,
            "classification": prediction
        }).scalar()
        connection.commit()

        current_time = datetime.now()
        return {
            "Classification" : prediction,
            "Confidence": score,
            "Time": current_time,
            "Prediction ID": prediction_id,
            "Model Version": data["Model Version"],
            "Source": data["Source"]
        }
    #This will also return an HTTP exception automatically from the classifier_model.py script

#The app sends at most 100 inbox messages; anything far above that is abuse
MAX_BATCH_SIZE = 500

#HTTP endpoint to make a bulk prediction -> This is only done once
@app.post("/predict-multiple")
@limiter.limit("1/day")
def predict_multiple(request: Request, messages:list[str] = Body(max_length=MAX_BATCH_SIZE, description="Multiple messages as an array input into the model. Predictions will be ham or spam, returned in the same order of messages. Useful for predicting previous messages"), device_id = Depends(auth.verify_token("access"))):
    with engine.connect() as connection:
        #Same logic as predict_one but just in a loop. Instead of calling predict_one endpoint multiple times, 
        #just call the predict_one function in the classifier model multiple times through just one API call.
        #This call will ONLY be made when the app is installed for the first time, and that's it. 
        results = []
        current_time = datetime.now()
        for result in classify(messages):
            #Adding current time since it wasn't natively returned
            result["Time"] = current_time
            prediction_id = connection.execute(text(""" 
            INSERT INTO prediction(device_id, confidence, classification) 
            VALUES(:device_id, :confidence, :classification) RETURNING id""" ), {
                "device_id": device_id,
                "confidence": result["Confidence"],
                "classification": result["Classification"]
            }).scalar()
            result["Prediction ID"] = prediction_id
            results.append(result)
        #One commit for the whole batch instead of one per message
        connection.commit()
        

        return {"Batch Predictions": results}

    #This will also return an HTTP exception automatically from the classifier_model.py script


#Just to see if the server is up and running
@app.get("/health")
@limiter.limit("60/hour")
def health(request: Request):
    return {"status": "ok", "model_loaded": classifier_model.data is not None}

#A feedback endpoint: users report misclassified predictions here, associated with the device 
@app.post("/feedback")
@limiter.limit("20/hour")
def give_feedback(request: Request, feedback: FeedbackMessage, device_id = Depends(auth.verify_token("access"))):
    with engine.connect() as connection:
        #A device may only give feedback on its own predictions
        owns_prediction = connection.execute(text("""SELECT 1 FROM prediction
        WHERE id = :prediction_id AND device_id = :device_id"""), {
            "prediction_id": feedback.prediction_id,
            "device_id": device_id
        }).scalar()
        if not owns_prediction:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prediction not found")

        consented = connection.execute(text("SELECT opt_in FROM consent WHERE device_id = :device_id"), {
            "device_id":device_id
        }).scalar()

        #Privacy rule enforced server-side: message text is only kept if the user opted in
        #AND the message is actually spam. Anything else is dropped even if the client sent it
        keep_message = bool(consented and feedback.actual == "spam" and feedback.message)

        #The label is recorded right away; the message text (if kept) goes through the retraining queue
        feedback_id = connection.execute((text("""
        INSERT INTO feedback(prediction_id, actual) VALUES(:prediction_id, :actual) RETURNING id""")), {
            "prediction_id": feedback.prediction_id,
            "actual": feedback.actual
        }).scalar()
        connection.commit()

        if keep_message and not ingest_queue.enqueue(feedback_id, feedback.message, classifier_model.MODEL_VERSION):
            #No Redis (local dev / outage): store directly, with the same consent checks the worker applies
            ingest_queue.store_message(connection, feedback_id, feedback.message)
            connection.commit()
        return {"Feedback": "Feedback received, we apologise for the inconvenience"}

@app.get("/predictions_today/{today}")
@limiter.limit("30/hour")
#Obtains predictions for either today or previous days
#Query parameter required determining if previous predictions should be returned or just today's
def get_predictions(request: Request, today: bool = Path(description="A boolean flag to retrieve today's predictions or previous predictions"), device_id = Depends(auth.verify_token("access"))):
    with engine.connect() as connection:
        current_date= datetime.now().date()
        predictions = None
        #Only want predictions of the previous 90 days max (this number can be edited too)
        max_days = 90
        #Each specific phone will only get their own predictions via the device_id filtering

        #Case where today's predictions must be retuned
        if today:
            predictions = connection.execute(text("""SELECT id, classification, confidence, 
            "timestamp" FROM prediction WHERE DATE("timestamp") = :current_date 
            AND device_id = :device_id"""), 
            {
            "current_date": current_date, 
            "device_id":device_id
            })
        #Case where previous predictions must be returned
        else:
            predictions = connection.execute(text("""SELECT id, classification, confidence,
            "timestamp" FROM prediction WHERE device_id = :device_id
            AND DATE("timestamp") > :current_date - :max_days * INTERVAL '1 day' """),
            {
            "current_date": current_date,
            "device_id":device_id,
            "max_days": max_days
            })
        results = []
        rows = predictions.fetchall()

        for row in rows:
            results.append({"Classification": row.classification, 
                            "Confidence": row.confidence, 
                            "Timestamp": row.timestamp,
                            "ID": row.id})


        return {"Predictions": results}    

@app.get("/statistics")
@limiter.limit("30/hour")
def statistics(request: Request, device_id = Depends(auth.verify_token("access"))):
    with engine.connect() as connection:
        #All per-device counts and averages in a single pass over the device's predictions
        #DATE_TRUNC('week', CURRENT_DATE) is the week's Monday, DATE_TRUNC('month', ...) the 1st of the month
        totals = connection.execute(text("""
        SELECT
            COUNT(*) FILTER (WHERE classification = 'spam') AS spam_count,
            COUNT(*) FILTER (WHERE classification = 'ham') AS ham_count,
            COUNT(*) FILTER (WHERE classification = 'spam' AND DATE("timestamp") = CURRENT_DATE) AS today_spam_count,
            COUNT(*) FILTER (WHERE classification = 'spam' AND DATE("timestamp") >= DATE_TRUNC('week', CURRENT_DATE)) AS week_spam_count,
            COUNT(*) FILTER (WHERE classification = 'spam' AND DATE("timestamp") >= DATE_TRUNC('month', CURRENT_DATE)) AS month_spam_count,
            AVG(confidence) AS avg_confidence_all,
            AVG(confidence) FILTER (WHERE classification = 'spam') AS avg_confidence_spam
        FROM prediction WHERE device_id = :device_id
        """), {"device_id": device_id}).one()

        spam_count = totals.spam_count
        ham_count = totals.ham_count
        total_messages = ham_count + spam_count
        spam_percentage = (spam_count/total_messages) * 100 if total_messages > 0 else 0
        today_spam_count = totals.today_spam_count
        week_spam_count = totals.week_spam_count
        month_spam_count = totals.month_spam_count
        avg_confidence_all = totals.avg_confidence_all
        avg_confidence_spam = totals.avg_confidence_spam

        #Will be used in bar chart showing the spam distribution per day for the week
        weekly_spam_distribution = connection.execute(text("""
        SELECT COUNT(*) AS "Count", DATE("timestamp") as "Date" FROM 
        prediction WHERE DATE("timestamp") >= 
        DATE_TRUNC('week', CURRENT_DATE) AND device_id = :device_id 
        AND classification = :classification GROUP BY DATE("timestamp") 
        ORDER BY DATE("timestamp") DESC
        """),
        {
            "device_id": device_id,
            "classification": "spam"

        }).fetchall()

        weekly_spam_distribution_data = []
        for row in weekly_spam_distribution:
            weekly_spam_distribution_data.append(
                {"Count": row.Count,
                "Date": str(row.Date)
                }
            )

        #Retrieves the number of feedback given per week
        num_feedback_given = connection.execute((text("""
        SELECT COUNT(*) FROM feedback JOIN prediction ON prediction.id = feedback.prediction_id
        WHERE DATE(feedback."timestamp") >= DATE_TRUNC('week', CURRENT_DATE) AND device_id = :device_id""")), 
        {
            "device_id": device_id
        }).scalar()

        return {
            "Spam Count": spam_count,
            "Ham Count": ham_count,
            "Total Messages": total_messages,
            "Spam Percentage": spam_percentage,
            "Today Spam Count": today_spam_count,
            "Week Spam Count": week_spam_count,
            "Month Spam Count": month_spam_count,
            "Weekly Spam Distribution": weekly_spam_distribution_data,
            "Average Confidence All": avg_confidence_all,
            "Average Confidence Spam": avg_confidence_spam,
            "Feedback Count": num_feedback_given
        }

#An exception handler that catches anything else that isn't an HTTP exception
@app.exception_handler(Exception)
async def handle_exception(request: Request, exception: Exception):
    print(exception) #Logs it to the server
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"message": "Oops, something went wrong. Please report to developper"},
    )# force rebuild
# force rebuild again