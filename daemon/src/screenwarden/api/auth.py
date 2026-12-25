import hashlib
import secrets
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

security = HTTPBasic()


def make_auth_checker(password_hash: str):
    def check_auth(credentials: HTTPBasicCredentials = Depends(security)):
        # Must match the hash written by `screenwarden install`
        supplied = hashlib.sha256(credentials.password.encode()).hexdigest()
        correct = secrets.compare_digest(supplied.encode(), password_hash.encode())
        if not correct:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect password",
                headers={"WWW-Authenticate": "Basic"},
            )
        return credentials.username
    return check_auth
