from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StringConstraints
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from cloud.db.session import get_db
from cloud.db.models import Child
from cloud.api.auth import get_current_family_id

router = APIRouter()


class ChildRequest(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]


def get_child_for_family(child_id: str, family_id: str, db: Session) -> Child:
    child = db.query(Child).filter_by(id=child_id, family_id=family_id).first()
    if not child:
        raise HTTPException(status_code=404, detail="Child not found")
    return child


def save(child: Child, db: Session) -> dict:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="There is already a child with this name")
    return {"id": child.id, "name": child.name}


@router.get("")
def list_children(
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    children = db.query(Child).filter_by(family_id=family_id).order_by(Child.created_at)
    return [{"id": c.id, "name": c.name} for c in children]


@router.post("", status_code=201)
def create_child(
    body: ChildRequest,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    child = Child(family_id=family_id, name=body.name)
    db.add(child)
    return save(child, db)


@router.put("/{child_id}")
def rename_child(
    child_id: str,
    body: ChildRequest,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    child = get_child_for_family(child_id, family_id, db)
    child.name = body.name
    return save(child, db)
