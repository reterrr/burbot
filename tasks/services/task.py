from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import (
    String,
    cast,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from sources.schemas.models import Source
from tasks.api import dto
from tasks.exceptions.exceptions import (
    CurrentWorkflowNotFound,
    TaskConflict,
    TaskNotFound,
    TaskValidationError,
    WorkflowNotFound,
)
from tasks.schemas.models import (
    Task,
    TaskReference,
    TaskStatus,
    TaskType,
    Workflow,
    WorkflowStatus,
    utc_now,
)
from tasks.services.display import (
    enrich_tasks,
    matching_source_ids,
    matching_task_ids,
    workflow_displays,
)

# ============================================================
# State transitions
# ============================================================


TASK_STATUS_TRANSITIONS: dict[
    TaskStatus,
    set[TaskStatus],
] = {
    TaskStatus.PENDING: {
        TaskStatus.IN_PROGRESS,
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },

    TaskStatus.IN_PROGRESS: {
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },

    # Allows retrying failed human work.
    TaskStatus.FAILED: {
        TaskStatus.PENDING,
        TaskStatus.IN_PROGRESS,
        TaskStatus.CANCELLED,
    },

    TaskStatus.COMPLETED: set(),

    TaskStatus.CANCELLED: set(),
}


# ============================================================
# Integrity helpers
# ============================================================


def _constraint_name(
        error: IntegrityError,
) -> str | None:
    original = error.orig

    diagnostic = (
            getattr(original, "diag", None)
            or getattr(original, "__cause__", None)
    )

    return getattr(
        diagnostic,
        "constraint_name",
        None,
    )


# ============================================================
# Service
# ============================================================


class TasksService:
    """
    Application service responsible for:

        - source processing workflows,
        - superseding old source generations,
        - task lifecycle,
        - task references,
        - notification/inbox queries.

    It deliberately does not resolve Source, Snapshot,
    Observation, or BusinessObject references.

    Those IDs belong to other bounded contexts.
    """

    def __init__(
            self,
            session: AsyncSession,
            *,
            commit: bool = True,
    ) -> None:
        self._session = session
        self._commit = commit

    # ========================================================
    # Transaction
    # ========================================================

    @asynccontextmanager
    async def _transaction(
            self,
    ) -> AsyncIterator[None]:
        if not self._commit:
            async with self._session.begin_nested():
                yield
            return
        try:
            yield

            await self._session.commit()

        except IntegrityError as error:
            await self._session.rollback()

            constraint = _constraint_name(
                error
            )

            if constraint == "uq_workflows_active_source":
                raise TaskConflict(
                    "Another active workflow already exists "
                    "for this source"
                ) from error

            if constraint == "uq_task_reference":
                raise TaskConflict(
                    "This reference is already attached "
                    "to the task"
                ) from error

            raise

        except BaseException:
            await self._session.rollback()
            raise

    # ========================================================
    # Internal getters
    # ========================================================

    async def _get_workflow(
            self,
            workflow_id: int,
            *,
            for_update: bool = False,
    ) -> Workflow:
        statement = (
            select(Workflow)
            .where(
                col(Workflow.id) == workflow_id
            )
        )

        if for_update:
            statement = (
                statement
                .with_for_update()
                .execution_options(
                    populate_existing=True
                )
            )

        workflow = await self._session.scalar(
            statement
        )

        if workflow is None:
            raise WorkflowNotFound(
                workflow_id
            )

        return workflow

    async def _get_task(
            self,
            task_id: int,
            *,
            for_update: bool = False,
    ) -> Task:
        statement = (
            select(Task)
            .where(
                col(Task.id) == task_id
            )
        )

        if for_update:
            statement = (
                statement
                .with_for_update()
                .execution_options(
                    populate_existing=True
                )
            )

        task = await self._session.scalar(
            statement
        )

        if task is None:
            raise TaskNotFound(
                task_id
            )

        return task

    async def _get_current_workflow(
            self,
            source_id: int,
            *,
            for_update: bool = False,
    ) -> Workflow | None:
        statement = (
            select(Workflow)
            .where(
                col(Workflow.source_id) == source_id,
                col(Workflow.status)
                == WorkflowStatus.ACTIVE,
            )
            .order_by(
                col(Workflow.id).desc()
            )
            .limit(1)
        )

        if for_update:
            statement = (
                statement
                .with_for_update()
                .execution_options(
                    populate_existing=True
                )
            )

        return await self._session.scalar(
            statement
        )

    # ========================================================
    # Guards
    # ========================================================

    @staticmethod
    def _ensure_workflow_active(
            workflow: Workflow,
    ) -> None:
        if workflow.status != WorkflowStatus.ACTIVE:
            raise TaskConflict(
                f"Workflow {workflow.id} is no longer active"
            )

    # ========================================================
    # DTO helpers
    # ========================================================

    @staticmethod
    def _workflow_response(
            workflow: Workflow,
    ) -> dto.WorkflowResponse:
        return dto.WorkflowResponse.model_validate(
            workflow
        )

    @staticmethod
    def _task_response(
            task: Task,
    ) -> dto.TaskResponse:
        return dto.TaskResponse.model_validate(
            task
        )

    @staticmethod
    def _allowed_statuses(task: Task, workflow: Workflow) -> list[TaskStatus]:
        if workflow.status == WorkflowStatus.ACTIVE:
            return sorted(TASK_STATUS_TRANSITIONS[task.status])
        return []

    async def _has_open_object_review(self, task: Task) -> bool:
        key = (task.metadata_json or {}).get("monitoringKey")
        if task.type != TaskType.REVIEW_BUSINESS_OBJECT or not isinstance(key, str):
            return False
        return await self._session.scalar(
            select(Task.id)
            .where(
                col(Task.workflow_id) == task.workflow_id,
                col(Task.id) != task.id,
                col(Task.type) == TaskType.REVIEW_BUSINESS_OBJECT,
                col(Task.status).in_([TaskStatus.PENDING, TaskStatus.IN_PROGRESS]),
                col(Task.metadata_json)["monitoringKey"].as_string() == key,
            )
            .limit(1)
        ) is not None

    async def _task_detail_response(
            self,
            task: Task,
            workflow: Workflow,
    ) -> dto.TaskDetailResponse:
        references = await self._session.scalars(
            select(TaskReference)
            .where(
                col(TaskReference.task_id)
                == task.id
            )
            .order_by(
                col(TaskReference.id)
            )
        )

        task_response = self._task_response(
            task
        )
        allowed = self._allowed_statuses(task, workflow)
        if TaskStatus.PENDING in allowed and await self._has_open_object_review(task):
            allowed = [TaskStatus.CANCELLED]

        return dto.TaskDetailResponse(
            **task_response.model_dump(),
            allowed_statuses=allowed,
            references=[
                dto.TaskReferenceResponse.model_validate(
                    reference
                )
                for reference in references
            ],
        )

    # ========================================================
    # Task creation
    # ========================================================

    async def _create_task_row(
            self,
            workflow_id: int,
            request: dto.TaskCreateRequest,
    ) -> Task:
        task = Task(
            workflow_id=workflow_id,

            type=request.type,
            reason=request.reason,

            status=TaskStatus.PENDING,

            title=request.title,
            description=request.description,

            metadata_json=request.metadata_json,
        )

        self._session.add(
            task
        )

        await self._session.flush()

        if task.id is None:
            raise RuntimeError(
                "Task has no id after flush"
            )

        for reference_request in request.references:
            self._session.add(
                TaskReference(
                    task_id=task.id,

                    role=reference_request.role,

                    reference_type=(
                        reference_request.reference_type
                    ),

                    reference_id=(
                        reference_request.reference_id
                    ),

                    metadata_json=(
                        reference_request.metadata_json
                    ),
                )
            )

        await self._session.flush()

        return task

    # ========================================================
    # Workflow lifecycle
    # ========================================================

    async def _cancel_stale_tasks(self, workflow_id, now):
        # Keep open monitoring reviews visible across snapshot generations.
        open_monitoring = col(Task.metadata_json)["monitoringKey"].as_string().is_not(None)
        await self._session.execute(
            update(Task)
            .where(col(Task.workflow_id) == workflow_id)
            .where(
                (col(Task.status) == TaskStatus.FAILED)
                | (col(Task.status).in_([TaskStatus.PENDING, TaskStatus.IN_PROGRESS])
                   & ~open_monitoring)
            )
            .values(status=TaskStatus.CANCELLED, completed_at=now)
        )

    async def _carry_monitoring_tasks(self, workflow):
        if workflow.previous_workflow_id is None:
            return
        await self._session.execute(
            update(Task)
            .where(
                col(Task.workflow_id) == workflow.previous_workflow_id,
                col(Task.status).in_([TaskStatus.PENDING, TaskStatus.IN_PROGRESS]),
                col(Task.metadata_json)["monitoringKey"].as_string().is_not(None),
            )
            .values(workflow_id=workflow.id)
        )

    async def start_source_workflow(
            self,
            source_id: int,
            request: dto.WorkflowStartRequest,
    ) -> dto.WorkflowStartResponse:
        """
        Create the current workflow for a new source snapshot.

        Important behaviour:

        Source #10
            Snapshot #100
                Workflow #1 ACTIVE

        new Snapshot #150 appears

            Workflow #1 -> SUPERSEDED
            unfinished tasks -> CANCELLED

            Workflow #2 -> ACTIVE

        Calling this method again with the SAME snapshot is
        idempotent: the existing workflow is returned.
        """

        async with self._transaction():
            current = await self._get_current_workflow(
                source_id,
                for_update=True,
            )

            # ------------------------------------------------
            # Idempotency:
            #
            # acquisition/event delivery may happen twice.
            # Do not create duplicate workflow generations.
            # ------------------------------------------------

            if (
                    current is not None
                    and current.source_snapshot_id
                    == request.source_snapshot_id
            ):
                tasks = await self._session.scalars(
                    select(Task)
                    .where(
                        col(Task.workflow_id)
                        == current.id
                    )
                    .order_by(
                        col(Task.id)
                    )
                )

                return dto.WorkflowStartResponse(
                    workflow=self._workflow_response(
                        current
                    ),
                    tasks=[
                        self._task_response(task)
                        for task in tasks
                    ],
                    created=False,
                )

            now = utc_now()

            previous_workflow_id: int | None = None

            # ------------------------------------------------
            # Supersede previous generation
            # ------------------------------------------------

            if current is not None:
                if current.id is None:
                    raise RuntimeError(
                        "Current Workflow has no id"
                    )

                previous_workflow_id = current.id

                current.status = (
                    WorkflowStatus.SUPERSEDED
                )

                current.superseded_at = now

                await self._cancel_stale_tasks(current.id, now)

            # ------------------------------------------------
            # New generation
            # ------------------------------------------------

            workflow = Workflow(
                key=request.key,

                source_id=source_id,

                source_snapshot_id=(
                    request.source_snapshot_id
                ),

                previous_workflow_id=(
                    previous_workflow_id
                ),

                status=WorkflowStatus.ACTIVE,

                metadata_json=request.metadata_json,
            )

            self._session.add(
                workflow
            )

            await self._session.flush()
            await self._carry_monitoring_tasks(workflow)

            if workflow.id is None:
                raise RuntimeError(
                    "Workflow has no id after flush"
                )

            created_tasks: list[Task] = []

            for task_request in request.tasks:
                task = await self._create_task_row(
                    workflow.id,
                    task_request,
                )

                created_tasks.append(
                    task
                )

            result = dto.WorkflowStartResponse(
                workflow=self._workflow_response(
                    workflow
                ),

                tasks=[
                    self._task_response(task)
                    for task in created_tasks
                ],

                created=True,
            )

        return result

    async def get_workflow(
            self,
            workflow_id: int,
            display: bool = False,
    ) -> dto.WorkflowResponse:
        workflow = await self._get_workflow(
            workflow_id
        )

        result = self._workflow_response(workflow)
        if display:
            result.display = (await workflow_displays(self._session, [workflow]))[workflow.id]
        return result

    async def get_current_workflow(
            self,
            source_id: int,
    ) -> dto.WorkflowResponse:
        workflow = await self._get_current_workflow(
            source_id
        )

        if workflow is None:
            raise CurrentWorkflowNotFound(
                source_id
            )

        return self._workflow_response(
            workflow
        )

    async def list_source_workflows(self, source_id, query, *, display=False, search=None):
        conditions = [Workflow.source_id == source_id] if source_id is not None else []
        if search:
            conditions.append(Workflow.source_id.in_(matching_source_ids(search)))
        total = await self._session.scalar(
            select(func.count()).select_from(Workflow).where(*conditions)
        )
        rows = (
            await self._session.scalars(
                select(Workflow)
                .where(*conditions)
                .order_by(Workflow.created_at.desc(), Workflow.id.desc())
                .offset(query.offset)
                .limit(query.limit)
            )
        ).all()
        displays = await workflow_displays(self._session, rows) if display else {}
        items = [self._workflow_response(row) for row in rows]
        for item in items:
            item.display = displays.get(item.id)
        return dto.WorkflowListResponse(
            items=items, total=total or 0, offset=query.offset, limit=query.limit
        )

    # ========================================================
    # Tasks
    # ========================================================

    async def create_workflow_task(
        self, workflow_id: int, request: dto.TaskCreateRequest
    ) -> dto.TaskDetailResponse:
        async with self._transaction():
            workflow = await self._get_workflow(workflow_id, for_update=True)
            self._ensure_workflow_active(workflow)
            if (request.source_id, request.source_snapshot_id) != (
                workflow.source_id, workflow.source_snapshot_id
            ):
                raise TaskConflict("The selected source or snapshot does not match this workflow")
            task = await self._create_task_row(workflow_id, request)
            return await self._task_detail_response(task, workflow)

    async def create_task(
            self,
            request: dto.TaskCreateRequest,
    ) -> dto.TaskDetailResponse:
        async with self._transaction():
            workflow = await self._get_current_workflow(
                request.source_id,
                for_update=True,
            )

            # ====================================================
            # Same snapshot -> reuse current workflow
            # ====================================================

            if (
                    workflow is not None
                    and workflow.source_snapshot_id
                    == request.source_snapshot_id
            ):
                pass

            # ====================================================
            # New snapshot -> supersede old generation
            # ====================================================

            else:
                now = utc_now()

                previous_workflow_id: int | None = None

                if workflow is not None:
                    if workflow.id is None:
                        raise RuntimeError(
                            "Workflow has no id"
                        )

                    previous_workflow_id = workflow.id

                    workflow.status = (
                        WorkflowStatus.SUPERSEDED
                    )
                    workflow.superseded_at = now

                    await self._cancel_stale_tasks(workflow.id, now)

                workflow = Workflow(
                    key="source_processing",

                    source_id=request.source_id,
                    source_snapshot_id=(
                        request.source_snapshot_id
                    ),

                    previous_workflow_id=(
                        previous_workflow_id
                    ),

                    status=WorkflowStatus.ACTIVE,
                )

                self._session.add(workflow)

                await self._session.flush()
                await self._carry_monitoring_tasks(workflow)

            # ====================================================
            # Create task in current generation
            # ====================================================

            if workflow.id is None:
                raise RuntimeError(
                    "Workflow has no id"
                )

            task = Task(
                workflow_id=workflow.id,

                type=request.type,
                reason=request.reason,

                status=TaskStatus.PENDING,

                title=request.title,
                description=request.description,

                metadata_json=request.metadata_json,
            )

            self._session.add(task)

            await self._session.flush()

            if task.id is None:
                raise RuntimeError(
                    "Task has no id"
                )

            for reference in request.references:
                self._session.add(
                    TaskReference(
                        task_id=task.id,

                        role=reference.role,

                        reference_type=(
                            reference.reference_type
                        ),

                        reference_id=(
                            reference.reference_id
                        ),

                        metadata_json=(
                            reference.metadata_json
                        ),
                    )
                )

            await self._session.flush()

            return await self._task_detail_response(
                task, workflow
            )
    async def get_task(
            self,
            task_id: int,
        display: bool = False,
    ) -> dto.TaskDetailResponse:
        task = await self._get_task(
            task_id
        )

        result = await self._task_detail_response(
            task, await self._get_workflow(task.workflow_id)
        )

        if display:
            await enrich_tasks(self._session, [result], detailed=True)
        return result

    async def list_workflow_tasks(
            self,
            workflow_id: int,
            query: dto.Pagination,
            display: bool = False,
    ) -> dto.TaskListResponse:
        await self._get_workflow(
            workflow_id
        )

        condition = (
                col(Task.workflow_id)
                == workflow_id
        )

        total = await self._session.scalar(
            select(func.count())
            .select_from(Task)
            .where(condition)
        )

        tasks = await self._session.scalars(
            select(Task)
            .where(condition)
            .order_by(
                col(Task.id)
            )
            .offset(query.offset)
            .limit(query.limit)
        )

        items = [self._task_response(task) for task in tasks]
        if display:
            await enrich_tasks(self._session, items)
        return dto.TaskListResponse(
            items=items,

            total=total or 0,
            offset=query.offset,
            limit=query.limit,
        )

    # ========================================================
    # Task status
    # ========================================================

    async def _lock_task_workflow(self, task_id: int) -> tuple[Task, Workflow]:
        task = await self._get_task(task_id)
        workflow = await self._get_workflow(task.workflow_id, for_update=True)
        # Workflow carry and monitoring aggregation also lock the workflow first.
        task = await self._get_task(task_id, for_update=True)
        if task.workflow_id != workflow.id:
            raise TaskConflict("Task moved to a new workflow. Reload the task.")
        self._ensure_workflow_active(workflow)
        return task, workflow

    async def change_task_status(
            self,
            task_id: int,
            request: dto.TaskStatusChangeRequest,
    ) -> dto.TaskDetailResponse:
        async with self._transaction():
            task, workflow = await self._lock_task_workflow(task_id)

            target_status = request.status

            if target_status == task.status:
                return await self._task_detail_response(
                    task, workflow
                )

            allowed = TASK_STATUS_TRANSITIONS[
                task.status
            ]

            if target_status not in allowed:
                raise TaskValidationError(
                    f"Cannot transition task {task.id} "
                    f"from {task.status} "
                    f"to {target_status}"
                )

            now = utc_now()

            # Retry.
            if (
                    task.status == TaskStatus.FAILED
                    and target_status
                    in {
                TaskStatus.PENDING,
                TaskStatus.IN_PROGRESS,
            }
            ):
                if await self._has_open_object_review(task):
                    raise TaskConflict("An open review already exists for this object and source.")
                task.completed_at = None

                if target_status == TaskStatus.PENDING:
                    task.started_at = None

            if (
                    target_status
                    == TaskStatus.IN_PROGRESS
                    and task.started_at is None
            ):
                task.started_at = now

            if target_status in {
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            }:
                if task.started_at is None:
                    task.started_at = now

                task.completed_at = now

            task.status = target_status

            await self._session.flush()

            result = await self._task_detail_response(
                task, workflow
            )

        return result

    # ========================================================
    # References
    # ========================================================

    async def add_task_reference(
            self,
            task_id: int,
            request: dto.TaskReferenceCreate,
    ) -> dto.TaskReferenceResponse:
        async with self._transaction():
            await self._lock_task_workflow(task_id)

            reference = TaskReference(
                task_id=task_id,

                role=request.role,

                reference_type=(
                    request.reference_type
                ),

                reference_id=(
                    request.reference_id
                ),

                metadata_json=(
                    request.metadata_json
                ),
            )

            self._session.add(
                reference
            )

            await self._session.flush()

            result = (
                dto.TaskReferenceResponse
                .model_validate(reference)
            )

        return result

    # ========================================================
    # Inbox / notification-like tasks
    # ========================================================

    @staticmethod
    def _inbox_conditions():
        return [
            col(Workflow.status) == WorkflowStatus.ACTIVE,
            col(Task.status).in_([TaskStatus.PENDING, TaskStatus.IN_PROGRESS]),
        ]

    async def get_inbox_count(
            self,
    ) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(Task)
            .join(
                Workflow,
                col(Workflow.id)
                == col(Task.workflow_id),
            )
            .where(*self._inbox_conditions())
        )

        return count or 0

    async def get_inbox(
            self,
            query: dto.InboxQuery,
            *, completed: bool = False,
    ) -> dto.TaskInboxResponse:
        filters = query.model_dump(
            mode="json", exclude={"offset", "limit", "display"}, exclude_none=True
        )
        conditions = (
            [Task.status == TaskStatus.COMPLETED] if completed else self._inbox_conditions()
        )
        columns = {
            "status": col(Task.status),
            "type": col(Task.type),
            "reason": col(Task.reason),
            "source_id": col(Workflow.source_id),
            "task_id": col(Task.id),
            "finding": Task.metadata_json["evidenceStatus"].as_string(),
        }
        conditions.extend(
            columns[name] == value for name, value in filters.items() if name in columns
        )
        if query.search:
            q = query.search.strip().lower()
            conditions.append(
                or_(func.strpos(func.lower(Task.title), q) > 0, Task.id.in_(matching_task_ids(q)))
            )
        ordering = {
            "source": (
                select(Source.url).where(Source.id == Workflow.source_id).scalar_subquery(),
                Workflow.source_id,
            ),
            "reason": (
                func.coalesce(
                    Task.metadata_json["evidenceStatus"].as_string(), cast(Task.reason, String)
                ),
            ),
            "status": (Task.status,),
        }.get(query.order, ())

        total = await self._session.scalar(
            select(func.count())
            .select_from(Task)
            .join(
                Workflow,
                col(Workflow.id)
                == col(Task.workflow_id),
            )
            .where(*conditions)
        )

        rows = await self._session.execute(
            select(
                Task,
                Workflow,
            )
            .join(
                Workflow,
                col(Workflow.id)
                == col(Task.workflow_id),
            )
            .where(*conditions)
            .order_by(
                *ordering, col(Task.created_at).desc(), col(Task.id).desc()
            )
            .offset(query.offset)
            .limit(query.limit)
        )

        items: list[dto.TaskInboxItem] = []

        for task, workflow in rows:
            items.append(
                dto.TaskInboxItem(
                    task=self._task_response(
                        task
                    ),

                    source_id=(
                        workflow.source_id
                    ),

                    source_snapshot_id=(
                        workflow.source_snapshot_id
                    ),

                    workflow_key=(
                        workflow.key
                    ),
                    allowed_statuses=self._allowed_statuses(task, workflow),
                )
            )

        if query.display:
            await enrich_tasks(self._session, [item.task for item in items])
        return dto.TaskInboxResponse(
            items=items,

            total=total or 0,
            offset=query.offset,
            limit=query.limit,
            applied_filters=filters,
        )
