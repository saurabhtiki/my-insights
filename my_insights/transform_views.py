"""Step 1 → "Upload & transform", and a dataset's "Change steps" (see transform_link.py)."""

import logging

from django.http import Http404
from django.shortcuts import redirect
from django.views.decorators.http import require_POST

from .transform_link import TransformUnavailable, open_transform, transform_available
from .workspace import current_workspace

logger = logging.getLogger(__name__)


@require_POST
def transform_start(request):
    """Open Transform Data with no tables: the user adds and cleans their data there."""
    if not transform_available():
        logger.info("Upload & transform refused: switched off or not installed")
        raise Http404("Upload & transform is switched off.")
    return _open(request)


@require_POST
def dataset_transform(request, dataset_id: int):
    """Open Transform Data again with the steps that made this dataset."""
    if not transform_available():
        logger.info("Change steps refused: Upload & transform is switched off or not installed")
        raise Http404("Upload & transform is switched off.")
    workspace, _ = current_workspace(request)
    dataset = workspace.datasets.get(dataset_id) if workspace else None
    if dataset is None or dataset.transform_source is None:
        logger.info("Change steps refused: dataset %s is not from Transform Data", dataset_id)
        return _refused(request, "This dataset is not from Transform Data any more.")
    source = dataset.transform_source
    return _open(request, source.recipe, source.group)


def _open(request, recipe=None, group=""):
    try:
        return redirect(open_transform(request, recipe, group))
    except TransformUnavailable as error:
        return _refused(request, str(error))


def _refused(request, message: str):
    workspace, _ = current_workspace(request, create=True)
    workspace.notice = message
    return redirect("my_insights:home")
