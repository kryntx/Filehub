"""Shared task-center routes: list, cancel, remove."""

from flask import Blueprint, jsonify

from app import taskcenter
from app.decorators import require_password
from app.errors import BadRequestError

bp = Blueprint('tasks', __name__)


@bp.route('/api/tasks')
def list_tasks():
    return jsonify({'tasks': taskcenter.list_public()})


@bp.route('/api/tasks/<task_id>/cancel', methods=['POST'])
@require_password
def cancel_task(task_id):
    err = taskcenter.request_cancel(task_id)
    if err:
        raise BadRequestError(err)
    return jsonify({'ok': True})


@bp.route('/api/tasks/<task_id>', methods=['DELETE'])
@require_password
def delete_task(task_id):
    # Removing a live task aborts it: workers poll registry existence.
    removed = taskcenter.remove(task_id)
    return jsonify({'removed': removed})
