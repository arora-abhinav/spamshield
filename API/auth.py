from fastapi import APIRouter, status, HTTPException, Request, Depends, Body
from datetime import timedelta, datetime, timezone
from typing import Annotated
import os
from jose import jwt, JWTError
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import uuid
import hashlib
from sqlalchemy import text
from database import engine
from rate_limiter import limiter


#Secret Key and algorithm being used to encode our access token
SECRET_KEY = os.getenv("SECRET_KEY")
ACCESS_TOKEN_EXPIRY_MINUTES = 30
REFRESH_TOKEN_EXPIRY_DAYS = 15
ALGORITHM = "HS256"

router = APIRouter()

#Only a SHA-256 hash of each refresh token is stored, so a database leak doesn't leak usable tokens
def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()

def create_token_pair(device_id: str):
    access_token = create_token(data={"device_id": device_id, "type": "access"}, expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRY_MINUTES))
    refresh_token = create_token(data={"device_id": device_id, "type": "refresh"}, expires_delta=timedelta(days=REFRESH_TOKEN_EXPIRY_DAYS))
    return access_token, refresh_token
security = HTTPBearer(auto_error=True)

#A universal token (access or refresh) that has 2 parameters a dict and an expires_delta one.
#To distinguish between the two, they can simply be assigned different parameters
def create_token(data:dict, expires_delta: timedelta):
    to_encode = data.copy()
    #Saying that an access token will expire in expire delta minutes from now 
    #Must be timezone-aware UTC: a naive local time is read as UTC by python-jose, so on any machine
    #behind UTC tokens would be born expired
    expire = datetime.now(timezone.utc) + expires_delta
    #jti makes every token unique, even two issued for the same device in the same second
    to_encode.update({"exp": expire, "jti": str(uuid.uuid4())})
    #Our access token will be a JWT
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, ALGORITHM)
    return encoded_jwt

# A verify token that will be used to obtain and return the device_id
#The HTTP bearer is a form of the Authorization Header that has "bearer token"
def verify_token(token_type: str):
    #An auxilary verify function into which the token_type is "baked into" via closure
    #Default values are evaluated once by fastAPI on startup so once verify_token is called at startup,
    #All subsequent calls lead directly to auxilary_verify because that is its returned function
    def auxilary_verify (credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)]):
        credential_exception = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate user")
        #Could automatically raise an error if the .decode function cannot verify that the token
        #contains the same decoded string as the signature
        try:
            payload = jwt.decode(credentials.credentials, SECRET_KEY, [ALGORITHM])
            device_id = payload.get("device_id")
            actual_token_type = payload.get("type")
            if device_id is None or actual_token_type != token_type:
                raise credential_exception

            #Returning credentials.credentials for the refresh endpoint to verify if the refresh token
            #exists in the first place
            return device_id
        except JWTError:
            raise credential_exception
    
    return auxilary_verify


#created the access and refresh tokens
@router.get("/register")
@limiter.limit("5/hour")
def register(request: Request):
    #device_id is a uuid (unique string)
    device_id = str(uuid.uuid4())
    access_token, refresh_token = create_token_pair(device_id)

    with engine.connect() as connection:
        connection.execute(text("""INSERT INTO device_refresh_token(device_id, refresh_token) 
        VALUES(:device_id, :refresh_token)"""), 
        {"device_id": device_id, "refresh_token": hash_token(refresh_token)})

        connection.commit()

    #Returning both access_tokens and refresh_tokens to the client
    return {"refresh_token": refresh_token, "access_token": access_token}

#This is when the access token expires
@router.get("/refresh")
@limiter.limit("10/hour")
def refresh(request: Request, credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)], device_id = Depends(verify_token("refresh"))):
    credential_exception = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate user")
    access_token, refresh_token = create_token_pair(device_id)

    with engine.connect() as connection:
        #Swap the stored token only if the presented token IS the current one. Doing the check and the
        #swap in one UPDATE means an old (already rotated) or stolen token is rejected, and two
        #concurrent refreshes with the same token can't both succeed
        result = connection.execute(text("""
        UPDATE device_refresh_token SET refresh_token = :new_token, "timestamp" = CURRENT_TIMESTAMP
        WHERE device_id = :device_id AND refresh_token = :old_token
        """), {"device_id": device_id, "old_token": hash_token(credentials.credentials), "new_token": hash_token(refresh_token)})

        if result.rowcount != 1:
            connection.rollback()
            raise credential_exception

        connection.commit()
        #Returning the new token pair to the client
        return {"refresh_token": refresh_token, "access_token": access_token}


#Restore a previous device session after app reinstall
#Accepts an existing device_id, verifies it exists, returns fresh JWT tokens without creating a new device
@router.post("/restore")
@limiter.limit("5/hour")
def restore(request: Request, device_id: str = Body(embed=True)):
    with engine.connect() as connection:
        #Check device_refresh_token table first (direct registration record)
        exists = connection.execute(text("""
            SELECT COUNT(*) FROM device_refresh_token WHERE device_id = :device_id
        """), {"device_id": device_id}).scalar()

        #Fall back to prediction table (device existed but refresh token may have been rotated out)
        if not exists:
            exists = connection.execute(text("""
                SELECT COUNT(*) FROM prediction WHERE device_id = :device_id LIMIT 1
            """), {"device_id": device_id}).scalar()

        if not exists:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")

        #Rotate refresh token
        connection.execute(text("""
            DELETE FROM device_refresh_token WHERE device_id = :device_id
        """), {"device_id": device_id})

        access_token, refresh_token = create_token_pair(device_id)

        connection.execute(text("""
            INSERT INTO device_refresh_token(device_id, refresh_token) VALUES(:device_id, :refresh_token)
        """), {"device_id": device_id, "refresh_token": hash_token(refresh_token)})

        connection.commit()
        return {"access_token": access_token, "refresh_token": refresh_token, "device_id": device_id}