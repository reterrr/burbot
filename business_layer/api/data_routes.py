"""HTTP operations for concrete business objects and value history."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, Query, Response, status

from business_layer.api.dependencies import DataServiceDep, SessionDep
from business_layer.schemas.models.dtos import (
    AssignFieldValuesRequest,
    BusinessDisplayContext,
    BusinessFieldOptions,
    BusinessObjectFieldValueRead,
    BusinessObjectRead,
    BusinessValueDisplay,
    CreateObjectRequest,
    CreateObjectResponse,
)
from monitoring.business_context import business_contexts, times
from monitoring.presentation import field_presentations

router = APIRouter(prefix="/business", tags=["business data"])


async def display_objects(session, objects, at, known_at):
    stamp = times(at, known_at)
    contexts = await business_contexts(session, [obj.id for obj in objects], **stamp)
    slots = [
        (field.business_entity_field_id, field.object_field_id)
        for obj in objects
        for field in obj.fields
    ]
    values = await field_presentations(session, slots, owners=objects, **stamp)
    for obj in objects:
        if context := contexts.get(obj.id):
            obj.display = BusinessDisplayContext.model_validate(context)
        for field in obj.fields:
            projection = values[field.business_entity_field_id, field.object_field_id]
            field.fieldLabel = projection["businessField"]["name"]
            if value := projection["canonicalDisplay"]:
                field.display = BusinessValueDisplay.model_validate(value)
    return objects


@router.get("/fields/{field_id}/options", response_model=BusinessFieldOptions)
async def business_field_options(
    field_id: int,
    session: SessionDep,
    search: str = Query("", max_length=250),
    offset: int = Query(0, ge=0),
):
    from monitoring.presentation import reference_options

    return await reference_options(session, field_id, search, offset)


@router.post(
    "/entities/{entity_id}/objects",
    response_model=CreateObjectResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_object(
    entity_id: int,
    service: DataServiceDep,
    payload: Annotated[CreateObjectRequest | None, Body()] = None,
) -> CreateObjectResponse:
    return await service.create_object(entity_id, payload.values if payload else None)


@router.get(
    "/entities/{entity_id}/objects",
    response_model=list[BusinessObjectRead],
)
async def list_objects(
    entity_id: int,
    session: SessionDep,
    service: DataServiceDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    include_archived: bool = False,
    at: datetime | None = None,
    known_at: datetime | None = None,
    display: bool = False,
    search: str | None = Query(None, max_length=250),
) -> list[BusinessObjectRead]:
    objects = await service.list_objects(
        entity_id,
        offset=offset,
        limit=limit,
        include_archived=include_archived,
        search=search,
        at=at,
        known_at=known_at,
    )
    return await display_objects(session, objects, at, known_at) if display else objects


@router.get("/objects/{object_id}/relationships", response_model=BusinessDisplayContext)
async def object_relationships(
    object_id: int,
    session: SessionDep,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    at: datetime | None = None,
    known_at: datetime | None = None,
):
    result = await business_contexts(
        session, [object_id], at=at, known=known_at, offset=offset, limit=limit
    )
    if object_id not in result:
        raise HTTPException(404, "Business object not found")
    return result[object_id]


@router.get(
    "/objects/{object_id}",
    response_model=BusinessObjectRead,
)
async def get_object(
    object_id: int,
    session: SessionDep,
    service: DataServiceDep,
    at: datetime | None = None,
    known_at: datetime | None = None,
    display: bool = False,
) -> BusinessObjectRead:
    obj = await service.get_object(object_id, at=at, known_at=known_at)
    if display:
        await display_objects(session, [obj], at, known_at)
    return obj


@router.patch(
    "/objects/{object_id}/values",
    response_model=BusinessObjectRead,
)
async def assign_object_field_values(
    object_id: int,
    payload: AssignFieldValuesRequest,
    service: DataServiceDep,
) -> BusinessObjectRead:
    return await service.assign_object_fields_values(
        object_id,
        payload.field_values,
        effective_at=payload.effective_at,
        expected_value_ids=payload.expected_value_ids,
        expected_collection_revisions=payload.expected_collection_revisions,
    )


@router.delete(
    "/objects/{object_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_object(
    object_id: int,
    service: DataServiceDep,
) -> Response:
    await service.delete_object(object_id)

    return Response(
        status_code=status.HTTP_204_NO_CONTENT,
    )


@router.get(
    "/object-fields/{object_field_id}/history",
    response_model=list[BusinessObjectFieldValueRead],
)
async def get_object_field_history(
    object_field_id: int,
    session: SessionDep,
    service: DataServiceDep,
    at: datetime | None = None,
    known_at: datetime | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    display: bool = False,
) -> list[BusinessObjectFieldValueRead]:
    rows = await service.get_object_field_value_history(
        object_field_id,
        at=at,
        known_at=known_at,
        offset=offset,
        limit=limit,
    )

    if display and rows:
        from monitoring.presentation import history_presentations

        await history_presentations(session, rows, at=at, known=known_at)
    return rows


@router.post("/objects/{object_id}/sync-fields", response_model=CreateObjectResponse)
async def sync_object_fields(object_id: int, service: DataServiceDep):
    return await service.sync_object_fields(object_id)


@router.post("/objects/{object_id}/archive", response_model=BusinessObjectRead)
async def archive_object(object_id: int, service: DataServiceDep):
    return await service.archive_object(object_id)


@router.post("/objects/{object_id}/restore", response_model=BusinessObjectRead)
async def restore_object(object_id: int, service: DataServiceDep):
    return await service.restore_object(object_id)
