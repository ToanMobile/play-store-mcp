"""Firebase Test Lab (Cloud Testing API): run Robo or instrumentation tests on devices.

The app and test files must already be in Cloud Storage (gs://...), and results are
written to a gs:// folder; the service account needs the roles Firebase Test Lab
Admin and Storage Object Admin on that bucket, in a project with the Cloud Testing
and Cloud Tool Results APIs enabled. Tests on physical devices are billed.
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from play_store_mcp.client import PlayStoreClientError
from play_store_mcp.google_api import GoogleApiClient, page_size, segment
from play_store_mcp.text_safety import clean_json

TEST_LAB_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
MAX_DEVICES = 50
# Google allows 60 minutes on virtual devices and 45 on physical ones, and refuses more.
MAX_TIMEOUT_SECONDS = 3600
_GCS = re.compile(r"gs://[a-z0-9][a-z0-9._-]{1,220}[a-z0-9](/[^\s]*)?")


class Device(BaseModel):
    """One device of the test matrix; ids from testlab_list_devices."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(..., description="Model id, e.g. 'oriole' or 'MediumPhone.arm'")
    version: str = Field(..., description="Android version id of that model, e.g. '33'")

    @field_validator("version", mode="before")
    @classmethod
    def _version_text(cls, value: Any) -> Any:
        """A model often sends 33 for "33"."""
        return str(value) if isinstance(value, int) and not isinstance(value, bool) else value

    locale: str = Field("en", description="Locale, e.g. 'en' or 'vi'")
    orientation: Literal["portrait", "landscape"] = "portrait"


def gcs_path(value: str, field: str, *, folder: bool = False) -> str:
    value = (value or "").strip()
    if not _GCS.fullmatch(value) or (folder and not value.endswith("/")):
        shape = "gs://bucket/folder/" if folder else "gs://bucket/path/app.apk"
        raise PlayStoreClientError(f"{field} must be a Cloud Storage path like {shape}")
    return value


def _file(path: str) -> dict[str, Any]:
    """An app file reference: an App Bundle goes in its own field."""
    return {"gcsPath": path}


def matrix_body(
    project_id: str,
    *,
    test_type: str,
    app_gcs_path: str,
    test_apk_gcs_path: str | None,
    devices: list[Device],
    results_gcs_path: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """The TestMatrix to create; every input checked first."""
    if test_type not in ("robo", "instrumentation"):
        raise PlayStoreClientError("test_type must be 'robo' or 'instrumentation'")
    app = gcs_path(app_gcs_path, "app_gcs_path")
    if not app.lower().endswith((".apk", ".aab")):
        raise PlayStoreClientError("app_gcs_path must name an .apk or .aab file")
    if (test_type == "instrumentation") != (test_apk_gcs_path is not None):
        raise PlayStoreClientError(
            "test_apk_gcs_path is needed for an instrumentation test, and only there"
        )
    if not 1 <= len(devices) <= MAX_DEVICES:
        raise PlayStoreClientError(f"Give 1 to {MAX_DEVICES} devices (testlab_list_devices)")
    if not 60 <= timeout_seconds <= MAX_TIMEOUT_SECONDS:
        raise PlayStoreClientError(f"timeout_seconds must be 60-{MAX_TIMEOUT_SECONDS}")
    app_field = (
        {"appBundle": {"bundleLocation": _file(app)}}
        if app.lower().endswith(".aab")
        else {"appApk": _file(app)}
    )
    if test_type == "robo":
        spec: dict[str, Any] = {"androidRoboTest": app_field}
    else:
        test_apk = gcs_path(test_apk_gcs_path or "", "test_apk_gcs_path")
        spec = {"androidInstrumentationTest": {**app_field, "testApk": _file(test_apk)}}
    spec["testTimeout"] = f"{timeout_seconds}s"
    return {
        "projectId": segment(project_id, "project_id"),
        "testSpecification": spec,
        "environmentMatrix": {
            "androidDeviceList": {
                "androidDevices": [
                    {
                        "androidModelId": segment(d.model, "model"),
                        "androidVersionId": segment(d.version, "version"),
                        "locale": segment(d.locale, "locale"),
                        "orientation": d.orientation,
                    }
                    for d in devices
                ]
            }
        },
        "resultStorage": {
            "googleCloudStorage": {
                "gcsPath": gcs_path(results_gcs_path, "results_gcs_path", folder=True)
            }
        },
        "clientInfo": {"name": "play-store-mcp"},
    }


def _summary(matrix: dict[str, Any]) -> dict[str, Any]:
    executions = []
    for execution in matrix.get("testExecutions", []):
        device = execution.get("environment", {}).get("androidDevice", {})
        details = execution.get("testDetails", {})
        executions.append(
            {
                "device": device,
                "state": execution.get("state"),
                "error": details.get("errorMessage"),
                "progress": details.get("progressMessages", [])[-3:],
            }
        )
    storage = matrix.get("resultStorage", {})
    return clean_json(  # type: ignore[no-any-return]
        {
            "matrix_id": matrix.get("testMatrixId"),
            "state": matrix.get("state"),
            "outcome": matrix.get("outcomeSummary"),
            "invalid_reason": matrix.get("invalidMatrixDetails"),
            "invalid_details": matrix.get("extendedInvalidMatrixDetails"),
            "results_url": storage.get("resultsUrl"),
            "results_gcs_path": storage.get("googleCloudStorage", {}).get("gcsPath"),
            "executions": executions,
        }
    )


class TestLabClient(GoogleApiClient):
    """Cloud Testing API v1, for Android."""

    __test__ = False  # not a pytest class

    API_NAME = "testing"
    API_VERSION = "v1"
    SCOPES = TEST_LAB_SCOPES
    LABEL = "Cloud Testing API (Firebase Test Lab)"

    def devices(
        self,
        project_id: str,
        form_factor: str | None,
        form: str | None,
        max_results: int,
    ) -> dict[str, Any]:
        limit = page_size(max_results, 500)
        request = (
            self._get_service()
            .testEnvironmentCatalog()
            .get(environmentType="ANDROID", projectId=segment(project_id, "project_id"))
        )
        catalog = self._call(request, "read the device catalog").get("androidDeviceCatalog", {})
        models = []
        for model in catalog.get("models", []):
            if form_factor and model.get("formFactor") != form_factor.strip().upper():
                continue
            if form and model.get("form") != form.strip().upper():
                continue
            if model.get("accessDeniedReasons"):
                continue
            models.append(
                {
                    "model": model.get("id"),
                    "name": model.get("name"),
                    "manufacturer": model.get("manufacturer"),
                    "form": model.get("form"),
                    "form_factor": model.get("formFactor"),
                    "versions": model.get("supportedVersionIds", []),
                }
            )
        return {
            "devices": clean_json(models[:limit]),
            "count": min(len(models), limit),
            "truncated": len(models) > limit,
            "versions": clean_json(
                [
                    {
                        "version": v.get("id"),
                        "api_level": v.get("apiLevel"),
                        "name": v.get("versionString"),
                    }
                    for v in catalog.get("versions", [])
                ]
            ),
        }

    def run(self, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        # The same requestId lets Google drop a repeated create instead of billing it twice.
        request = (
            self._get_service()
            .projects()
            .testMatrices()
            .create(
                projectId=segment(project_id, "project_id"), requestId=uuid.uuid4().hex, body=body
            )
        )
        return _summary(self._call(request, "start the test", changes=True))

    def get(self, project_id: str, matrix_id: str) -> dict[str, Any]:
        request = (
            self._get_service()
            .projects()
            .testMatrices()
            .get(
                projectId=segment(project_id, "project_id"),
                testMatrixId=segment(matrix_id, "matrix_id"),
            )
        )
        return _summary(self._call(request, "read the test"))

    def cancel(self, project_id: str, matrix_id: str) -> dict[str, Any]:
        request = (
            self._get_service()
            .projects()
            .testMatrices()
            .cancel(
                projectId=segment(project_id, "project_id"),
                testMatrixId=segment(matrix_id, "matrix_id"),
            )
        )
        answer = self._call(request, "cancel the test", changes=True)
        return {"state": answer.get("testState")}
