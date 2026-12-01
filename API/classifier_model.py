import json
import math
import text_utils
from fastapi import HTTPException, status
import os
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

#Version tag for the model in model_params.json. Stored alongside semantic cache entries so a
#retrained model never serves answers cached from an older one
MODEL_VERSION = os.getenv("MODEL_VERSION", "v1")

global data
with open(os.path.join(BASE_DIR, "model_params.json")) as params:
    data = json.load(params)

class_ratio_map = data["Class ratios"]
phi_dict = data["Phi dict"]
n_train = data["Train examples length"]
vocab_size = data["Vocab size"]
vocab_list = data["Vocab list"]
idf = data["IDF"]
 

#Precomputed once at startup instead of on every prediction:
#log(phi) per class as a list indexed by vocab index, and log(prior) per class
log_phi = {c: [math.log(phi_dict[str(c) + str(i)]) for i in range(vocab_size)] for c in class_ratio_map}
log_prior = {c: math.log(class_ratio_map[c] / n_train) for c in class_ratio_map}

#Sparse version of text_utils.vectorize_single (count=True, with IDF): returns {vocab index: TF-IDF weight}
#for only the words that appear in the message. Same arithmetic, so scores match the dense version exactly
def vectorize_sparse(tokens):
    weights = {}
    total_tokens = len(tokens) if len(tokens) > 0 else 1
    for token in tokens:
        idx = vocab_list.get(token)
        if idx is not None:
            tf = weights.get(idx, 0.0) / total_tokens
            weights[idx] = (tf + (1 / total_tokens)) * idf[idx]
    return weights

def predict_one(message):
    try:
        tokenized_msg = text_utils.tokenize(message)
        weights = vectorize_sparse(tokenized_msg)
        #Summing in vocab-index order keeps floating point results identical to the dense loop
        indices = sorted(weights)
        scores = {}
        for element in class_ratio_map:
            class_log_phi = log_phi[element]
            s = 0
            for i in indices:
                s += weights[i] * class_log_phi[i]
            scores[element] = log_prior[element] + s

        label = max(scores, key=scores.get)

        # Softmax normalization for confidence
        max_score = max(scores.values())
        exp_scores = {k: math.exp(v - max_score) for k, v in scores.items()}
        total = sum(exp_scores.values())
        confidence = exp_scores[label] / total
        
        #Threshold that only shows a prediction of spam if it is really confident that it is a spam
        if label == "spam" and confidence < 0.88:
            label = "ham"

        return {"Classification": label, "Confidence": round(confidence, 4)}
    
    except Exception as e:
        print(e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Oops, something went wrong. Please report to developper")

def predict_multiple(messages):
    results = []
    for message in messages:
        results.append(predict_one(message))
    
    return results

