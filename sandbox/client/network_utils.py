"""Network utilities for sandbox client checkpoint operations.

This module handles HTTP requests and error handling for checkpoint-related
operations with the sandbox service.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import requests


class CheckpointError(Exception):
    """Base exception for checkpoint-related errors."""

    pass


class CheckpointNotYetUploadedError(CheckpointError):
    """Raised when a checkpoint is not yet uploaded but is expected to be available soon.

    This error is retryable - the client should retry the request after a short delay.
    """

    pass


class MissingCheckpointError(CheckpointError):
    """Raised when a checkpoint is permanently missing or unavailable.

    This error is NOT retryable - the checkpoint does not exist.
    """

    pass


@dataclass
class CheckpointRestoreRequest:
    """Request to restore a checkpoint."""

    checkpoint_id: str
    timeout_seconds: float = 30.0


def _handle_error_response(response: requests.Response) -> None:
    """Handle error responses from the checkpoint service.

    This function checks for specific error types in the response text and raises
    appropriate exceptions. Retryable errors (like CheckpointNotYetUploadedError)
    should be caught by the caller and retried.

    Args:
        response: The HTTP response object from the checkpoint service.

    Raises:
        CheckpointNotYetUploadedError: If the checkpoint is not yet uploaded (retryable).
        MissingCheckpointError: If the checkpoint is missing (not retryable).
        requests.HTTPError: For other HTTP errors.
    """
    if response.status_code >= 400:
        # Check for retryable checkpoint errors first
        if "CheckpointNotYetUploaded" in response.text:
            raise CheckpointNotYetUploadedError(
                f"Checkpoint not yet uploaded, will retry: {response.text}"
            )

        # Fix: Treat CheckpointLayerMissingZfile as retryable (same as CheckpointNotYetUploaded)
        # This handles the case where a lazily-uploaded checkpoint's zfile hasn't been
        # uploaded to GCS yet when a restore request comes in on the same pod.
        if "CheckpointLayerMissingZfile" in response.text:
            raise CheckpointNotYetUploadedError(
                "Checkpoint layer zfile not yet uploaded, will retry"
            )

        # Non-retryable checkpoint error
        if "checkpoint" in response.text.lower():
            raise MissingCheckpointError(f"Checkpoint error: {response.text}")

        response.raise_for_status()


def restore_checkpoint(
    base_url: str,
    request: CheckpointRestoreRequest,
    max_retries: int = 3,
    retry_delay: float = 1.0,
) -> dict[str, Any]:
    """Restore a checkpoint from the sandbox service.

    This function handles retrying for transient errors like CheckpointNotYetUploadedError,
    which can occur when a lazily-uploaded checkpoint hasn't finished uploading yet.

    Args:
        base_url: The base URL of the sandbox service.
        request: The checkpoint restore request.
        max_retries: Maximum number of retry attempts for retryable errors.
        retry_delay: Initial delay between retries (doubles each retry).

    Returns:
        The response data from the checkpoint service.

    Raises:
        MissingCheckpointError: If the checkpoint is permanently missing.
        CheckpointNotYetUploadedError: If retries are exhausted and checkpoint still not ready.
        requests.RequestException: For network errors.
    """
    url = f"{base_url}/checkpoint/restore"
    payload = {"checkpoint_id": request.checkpoint_id}

    last_error: Exception | None = None
    delay = retry_delay

    for attempt in range(max_retries + 1):
        try:
            response = requests.post(
                url,
                json=payload,
                timeout=request.timeout_seconds,
            )
            _handle_error_response(response)
            return response.json()
        except CheckpointNotYetUploadedError as e:
            last_error = e
            if attempt < max_retries:
                time.sleep(delay)
                delay *= 2  # Exponential backoff
            continue
        except MissingCheckpointError:
            # Non-retryable error, raise immediately
            raise

    # Exhausted retries
    if last_error is not None:
        raise last_error
    raise CheckpointNotYetUploadedError("Checkpoint restore failed after retries")


def _handle_streaming_error_response(response: requests.Response) -> None:
    """Handle error responses for streaming checkpoint operations.

    This is a second copy of the error handling logic used for streaming
    checkpoint operations that need the same retryable error handling.

    Args:
        response: The HTTP response object from the checkpoint service.

    Raises:
        CheckpointNotYetUploadedError: If the checkpoint is not yet uploaded (retryable).
        MissingCheckpointError: If the checkpoint is missing (not retryable).
        requests.HTTPError: For other HTTP errors.
    """
    if response.status_code >= 400:
        # Check for retryable checkpoint errors first
        if "CheckpointNotYetUploaded" in response.text:
            raise CheckpointNotYetUploadedError(
                f"Checkpoint not yet uploaded, will retry: {response.text}"
            )

        # Fix: Treat CheckpointLayerMissingZfile as retryable (same as CheckpointNotYetUploaded)
        # This handles the case where a lazily-uploaded checkpoint's zfile hasn't been
        # uploaded to GCS yet when a restore request comes in on the same pod.
        if "CheckpointLayerMissingZfile" in response.text:
            raise CheckpointNotYetUploadedError(
                "Checkpoint layer zfile not yet uploaded, will retry"
            )

        # Non-retryable checkpoint error
        if "checkpoint" in response.text.lower():
            raise MissingCheckpointError(f"Checkpoint error: {response.text}")

        response.raise_for_status()


def stream_checkpoint_restore(
    base_url: str,
    request: CheckpointRestoreRequest,
    max_retries: int = 3,
    retry_delay: float = 1.0,
) -> requests.Response:
    """Stream a checkpoint restore from the sandbox service.

    Similar to restore_checkpoint but returns a streaming response for
    large checkpoint data.

    Args:
        base_url: The base URL of the sandbox service.
        request: The checkpoint restore request.
        max_retries: Maximum number of retry attempts for retryable errors.
        retry_delay: Initial delay between retries (doubles each retry).

    Returns:
        The streaming response from the checkpoint service.

    Raises:
        MissingCheckpointError: If the checkpoint is permanently missing.
        CheckpointNotYetUploadedError: If retries are exhausted and checkpoint still not ready.
        requests.RequestException: For network errors.
    """
    url = f"{base_url}/checkpoint/restore/stream"
    payload = {"checkpoint_id": request.checkpoint_id}

    last_error: Exception | None = None
    delay = retry_delay

    for attempt in range(max_retries + 1):
        try:
            response = requests.post(
                url,
                json=payload,
                timeout=request.timeout_seconds,
                stream=True,
            )
            _handle_streaming_error_response(response)
            return response
        except CheckpointNotYetUploadedError as e:
            last_error = e
            if attempt < max_retries:
                time.sleep(delay)
                delay *= 2  # Exponential backoff
            continue
        except MissingCheckpointError:
            # Non-retryable error, raise immediately
            raise

    # Exhausted retries
    if last_error is not None:
        raise last_error
    raise CheckpointNotYetUploadedError(
        "Streaming checkpoint restore failed after retries"
    )
