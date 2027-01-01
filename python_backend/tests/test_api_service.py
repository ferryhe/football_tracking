from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import cv2
import numpy as np
import yaml
from fastapi import HTTPException
from pydantic import ValidationError

from football_tracking.api.app import create_app
from football_tracking.api.routes import inputs as input_routes
from football_tracking.api.routes import runs as run_routes
from football_tracking.api.routes.ai import approve_improvements as approve_improvements_route
from football_tracking.api.routes.ai import improve as improve_route
from football_tracking.api.routes.artifacts import get_artifact
from football_tracking.api.schemas import (
    AIFrameWindow,
    AIImproveApprovalRequest,
    AIImproveRequest,
    CreateRunRequest,
    HighlightRenderRequest,
)
from football_tracking.api.service import ApiService
from football_tracking.chunk_runner import build_high_recall_window_config
from football_tracking.config import load_config
from football_tracking.final_artifact_manifest import write_final_artifact_manifest
from football_tracking.high_recall_windows import approved_action_windows_from_report
from football_tracking.metrics import write_run_artifacts
from football_tracking.trial_diagnosis import production_tuning_values_sha256


def build_sample_config(output_dir: str = "./outputs/kept_baseline") -> dict[str, object]:
    return {
        "input_video": "./data/input.mp4",
        "output_dir": output_dir,
        "detector": {
            "model_path": "./weights/football_ball_yolo.pt",
        },
        "postprocess": {
            "enabled": True,
            "max_detected_island_length": 2,
            "low_confidence_threshold": 0.45,
        },
        "follow_cam": {
            "enabled": True,
            "glide_pan_smoothing": 0.12,
            "catch_up_pan_smoothing": 0.24,
            "zoom_out_confirm_frames": 4,
            "zoom_in_confirm_frames": 8,
            "zoom_hold_frames_after_change": 10,
        },
        "scene_bias": {
            "dynamic_air_recovery": {
                "enabled": True,
                "tentative_reacquire_confidence_threshold": 0.30,
                "tentative_reacquire_score_threshold": 0.38,
            }
        },
    }


class ApiServiceSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.temp_dir.name)
        for relative_path in ("config", "data", "outputs", "weights"):
            (self.repo_root / relative_path).mkdir(parents=True, exist_ok=True)

        self.write_text("data/input.mp4", "fake video")
        self.write_text("data/clip.mov", "supported second video")
        self.write_text("data/ignore.txt", "not a video")
        self.write_text("weights/football_ball_yolo.pt", "fake model")
        self.write_yaml("config/default.yaml", build_sample_config())
        self.write_yaml("config/alt.yaml", build_sample_config("./outputs/alt_run"))

        self.service = ApiService(self.repo_root)

    def tearDown(self) -> None:
        self.service.close()
        self.temp_dir.cleanup()

    def write_text(self, relative_path: str, content: str) -> Path:
        path = self.repo_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def create_directory_link(self, link: Path, target: Path) -> None:
        link.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
                check=False,
            )
            if completed.returncode != 0:
                self.skipTest(f"Directory junction unavailable: {completed.stderr or completed.stdout}")
            return
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlink unavailable: {exc}")

    @staticmethod
    def remove_directory_link(link: Path) -> None:
        if not os.path.lexists(link):
            return
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()

    def write_json(self, relative_path: str, payload: object) -> Path:
        path = self.repo_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def write_review_packets(self, output_name: str, *packet_ids: str) -> Path:
        return self.write_json(
            f"outputs/{output_name}/review_packets.json",
            {
                "packets": [
                    {
                        "packet_id": packet_id,
                        "source": {"kind": "test", "start_frame": 1, "end_frame": 2},
                        "window": {"start_frame": 1, "end_frame": 2},
                    }
                    for packet_id in packet_ids
                ]
            },
        )

    def test_annotation_probe_getter_uses_verified_persisted_record_not_public_view(self) -> None:
        public_view = {"job_id": "probe-example", "status_url": "/api/v1/detector-probes/probe-example"}
        persisted_record = {"job_id": "probe-example", "resource_sha256": "a" * 64}
        detector_development = mock.Mock()
        detector_development.get_probe.return_value = public_view
        detector_development.get_verified_probe_job_record.return_value = persisted_record

        with mock.patch.object(
            self.service,
            "_detector_development_service",
            return_value=detector_development,
        ):
            self.assertEqual(public_view, self.service.get_detector_probe("probe-example"))
            self.assertEqual(persisted_record, self.service._get_verified_detector_probe("probe-example"))

        detector_development.get_probe.assert_called_once_with("probe-example")
        detector_development.get_verified_probe_job_record.assert_called_once_with("probe-example")
        detector_development.get_verified_probe.assert_not_called()

        annotation_service = self.service._ball_annotation_service()
        self.assertIs(annotation_service._get_probe.__self__, self.service)
        self.assertIs(annotation_service._get_probe.__func__, ApiService._get_verified_detector_probe)

    def decode_preview_image(self, data_url: str) -> np.ndarray:
        encoded = data_url.split(",", 1)[1]
        buffer = np.frombuffer(base64.b64decode(encoded), dtype=np.uint8)
        image = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
        self.assertIsNotNone(image)
        return image

    def write_yaml(self, relative_path: str, payload: object) -> Path:
        path = self.repo_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(payload, sort_keys=False, allow_unicode=False), encoding="utf-8")
        return path

    def write_csv(self, relative_path: str, rows: list[dict[str, object]]) -> Path:
        if not rows:
            raise ValueError("rows must not be empty")
        headers = list(rows[0].keys())
        lines = [",".join(headers)]
        for row in rows:
            lines.append(",".join(str(row[key]) for key in headers))
        return self.write_text(relative_path, "\n".join(lines) + "\n")

    def file_fingerprint(self, path: Path) -> tuple[str, int]:
        return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns

    def versioned_production_trial_patch(self) -> dict[str, object]:
        resolved = self.service.get_config("default.yaml")["resolved"]
        controls = self.service.get_trial_tuning_schema()["controls"]

        def value_at_path(path: str) -> object:
            current: object = resolved
            for part in path.split("."):
                self.assertIsInstance(current, dict)
                current = current[part]  # type: ignore[index]
            return current

        values = {control["path"]: value_at_path(control["path"]) for control in controls}
        values["detector.confidence_threshold"] = 0.16
        input_video = str((self.repo_root / "data" / "input.mp4").resolve())
        return {
            "input_video": input_video,
            "detector": {"confidence_threshold": 0.16},
            "filtering": {"roi": [10, 20, 600, 340]},
            "scene_bias": {
                "enabled": True,
                "ground_zones": [
                    {
                        "name": "production_field",
                        "points": [[10, 20], [600, 20], [600, 340], [10, 340]],
                    }
                ],
                "negative_rois": [],
            },
            "postprocess": {"enabled": True},
            "follow_cam": {"enabled": True},
            "runtime": {"start_frame": 0, "max_frames": 240},
            "metadata": {
                "production_workflow": {"purpose": "production_trial"},
                "production_tuning": {
                    "schema_version": "1.0",
                    "version_id": "tuning-v1",
                    "parent_version_id": None,
                    "created_at": "2026-07-17T12:00:00.000Z",
                    "values_sha256": production_tuning_values_sha256(values),
                    "values": values,
                    "history": [],
                },
            },
        }

    def production_trial_note(
        self,
        *,
        workflow_id: str = "workflow-a",
        output_id: str = "trial-a",
        generation: int = 1,
        **overrides: object,
    ) -> dict[str, object]:
        note: dict[str, object] = {
            "schema_version": "1.0",
            "purpose": "production_trial",
            "workflow_id": workflow_id,
            "submission_id": f"submission-{output_id}",
            "output_id": output_id,
            "generation": generation,
            "calibration_digest": "1" * 64,
            "intent_sha256": "2" * 64,
            "start_frame": 0,
            "max_frames": 240,
            "enable_postprocess": True,
            "enable_follow_cam": True,
        }
        note.update(overrides)
        return note

    def production_trial_request(
        self,
        *,
        run_id: str,
        patch: dict[str, object] | None = None,
        workflow_id: str = "workflow-a",
        generation: int = 1,
        parent_run_id: str | None = None,
        input_video: str | None = None,
        note_overrides: dict[str, object] | None = None,
        config_name: str = "default.yaml",
    ) -> dict[str, object]:
        output_id = run_id.removeprefix("production_trial_")
        resolved_input = input_video or str((self.repo_root / "data" / "input.mp4").resolve())
        note = self.production_trial_note(
            workflow_id=workflow_id,
            output_id=output_id,
            generation=generation,
        )
        note.update(note_overrides or {})
        effective_patch = json.loads(json.dumps(patch or self.versioned_production_trial_patch()))
        source_stat = Path(resolved_input).stat()
        metadata = effective_patch.setdefault("metadata", {})
        metadata["production_workflow"] = {
            **note,
            "source_signature": {
                "path": resolved_input,
                "size_bytes": source_stat.st_size,
                "modified_at": datetime.fromtimestamp(
                    source_stat.st_mtime,
                    tz=timezone.utc,
                ).isoformat(),
            },
            "output_dir_name": run_id,
        }
        return {
            "config_name": config_name,
            "input_video": resolved_input,
            "output_dir_name": run_id,
            "parent_run_id": parent_run_id,
            "config_patch": effective_patch,
            "enable_postprocess": True,
            "enable_follow_cam": True,
            "start_frame": 0,
            "max_frames": 240,
            "notes": json.dumps(note),
        }

    def create_passive_production_trial(
        self,
        *,
        run_id: str,
        patch: dict[str, object] | None = None,
        workflow_id: str = "workflow-a",
        generation: int = 1,
        parent_run_id: str | None = None,
        input_video: str | None = None,
        note_overrides: dict[str, object] | None = None,
        config_name: str = "default.yaml",
    ) -> dict[str, object]:
        class PassiveThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._alive = False

            def start(self) -> None:
                self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        request = self.production_trial_request(
            run_id=run_id,
            patch=patch,
            workflow_id=workflow_id,
            generation=generation,
            parent_run_id=parent_run_id,
            input_video=input_video,
            note_overrides=note_overrides,
            config_name=config_name,
        )
        with mock.patch("football_tracking.api.service.threading.Thread", PassiveThread):
            return self.service.create_run(request)

    def mark_run_completed(self, run_id: str) -> None:
        registry = self.service._read_registry()
        run = next(item for item in registry["runs"] if item["run_id"] == run_id)
        run["status"] = "completed"
        run["started_at"] = "2026-07-17T12:00:00+00:00"
        run["completed_at"] = "2026-07-17T12:01:00+00:00"
        self.service._write_registry(registry)

    def complete_production_trial_via_execute_run(
        self,
        run: dict[str, object],
    ) -> dict[str, Any]:
        class SuccessfulPipeline:
            def __init__(self, app_config) -> None:
                self.app_config = app_config

            def run(self, progress_callback=None, should_cancel=None) -> None:
                self.app_config.output_dir.mkdir(parents=True, exist_ok=True)
                (self.app_config.output_dir / "ball_track.csv").write_text(
                    "Frame,X,Y,Confidence,Status\n0,10,20,0.9000,Detected\n",
                    encoding="utf-8",
                )

        config = load_config(Path(str(run["config_path"])))
        with mock.patch("football_tracking.api.service.BallTrackingPipeline", SuccessfulPipeline):
            self.service._execute_run(str(run["run_id"]), config, threading.Event())
        return self.service.get_run(str(run["run_id"]))

    def assert_failed_trial_creation_left_no_side_effects(self, run_id: str) -> None:
        registry = self.service._read_registry()
        self.assertNotIn(run_id, {item.get("run_id") for item in registry["runs"]})
        self.assertNotIn(run_id, self.service._active_threads)
        self.assertNotIn(run_id, self.service._cancel_events)
        self.assertFalse(
            any(self.service.generated_config_dir.glob(f"*{run_id}*.yaml")),
        )
        output_dir = self.service._build_run_output_dir(
            run_id=run_id,
            input_video=(self.repo_root / "data" / "input.mp4").resolve(),
        )
        self.assertFalse(output_dir.exists())

    def test_production_trial_tuning_schema_is_bounded_and_localized(self) -> None:
        schema = self.service.get_trial_tuning_schema()

        self.assertEqual("1.0", schema["schema_version"])
        controls = schema["controls"]
        self.assertEqual(39, len(controls))
        paths = {control["path"] for control in controls}
        self.assertEqual(len(controls), len(paths))
        self.assertNotIn("detector.model_path", paths)
        generic_descriptions = {
            "Detector setting that affects ball detection quality or speed.",
            "Tiled detection setting for finding small balls in large frames.",
            "Candidate filtering rule applied after detection.",
            "Selection scoring weight; higher values make this factor more important.",
            "Candidate scoring and acceptance rule.",
            "Temporal tracking and prediction rule.",
            "Postprocess cleanup option for raw tracks.",
        }
        generic_descriptions_zh = {
            "\u68c0\u6d4b\u5668\u53c2\u6570\uff0c\u5f71\u54cd\u627e\u7403\u8d28\u91cf\u6216\u63a8\u7406\u901f\u5ea6\u3002",
            "\u5207\u7247\u68c0\u6d4b\u53c2\u6570\uff0c\u7528\u6765\u5728\u5927\u753b\u9762\u91cc\u627e\u5c0f\u7403\u3002",
            "\u68c0\u6d4b\u540e\u7684\u5019\u9009\u8fc7\u6ee4\u89c4\u5219\u3002",
            "\u5019\u9009\u70b9\u7efc\u5408\u8bc4\u5206\u6743\u91cd\uff0c\u6570\u503c\u8d8a\u5927\u8fd9\u4e2a\u56e0\u7d20\u8d8a\u91cd\u8981\u3002",
            "\u5019\u9009\u70b9\u8bc4\u5206\u548c\u63a5\u53d7\u89c4\u5219\u3002",
            "\u8de8\u5e27\u8ffd\u8e2a\u3001\u5339\u914d\u548c\u9884\u6d4b\u89c4\u5219\u3002",
            "\u539f\u59cb\u8f68\u8ff9\u7684\u540e\u5904\u7406\u6e05\u6d17\u9009\u9879\u3002",
        }
        for control in controls:
            description = control["description"]
            description_zh = control["description_zh"]
            self.assertEqual(description.strip(), description)
            self.assertEqual(description_zh.strip(), description_zh)
            self.assertNotIn(description, generic_descriptions)
            self.assertNotIn(description_zh, generic_descriptions_zh)
            self.assertNotIn("<", description)
            self.assertNotIn(">", description)
            self.assertNotIn("<", description_zh)
            self.assertNotIn(">", description_zh)
            if control["kind"] in {"number", "integer"}:
                self.assertLess(control["minimum"], control["maximum"])
                self.assertGreater(control["step"], 0)

        self.assertEqual(len(controls), len({control["description"] for control in controls}))
        self.assertEqual(len(controls), len({control["description_zh"] for control in controls}))

        by_path = {control["path"]: control for control in controls}
        semantic_markers = {
            "detector.allowed_labels": (("label mismatch",), ("\u7c7b\u522b\u540d\u4e0d\u5339\u914d",)),
            "detector.image_size": (("GPU memory",), ("\u663e\u5b58",)),
            "sahi.postprocess_match_threshold": (("Lower values merge",), ("\u8c03\u4f4e", "\u5408\u5e76")),
            "filtering.min_width": (("tiny-ball",), ("\u5c0f\u7403",)),
            "selection.min_accept_score": (("track history",), ("\u5df2\u6709\u8f68\u8ff9",)),
            "selection.weights.acceleration_penalty": (("negative penalty",), ("\u8d1f\u5411\u6263\u5206",)),
            "selection.priors.enabled": (("available player-foot",), ("\u53ef\u7528\u7684\u7403\u5458\u811a\u70b9",)),
            "tracking.max_speed": (("not a hard cutoff",), ("\u4e0d\u662f\u786c\u8fc7\u6ee4",)),
            "tracking.max_acceleration": (("Larger values tolerate",), ("\u8c03\u5927", "\u5bb9\u5fcd")),
            "postprocess.stable_segment_min_length": (("fewer cleanups",), ("\u6e05\u7406\u66f4\u5c11",)),
            "postprocess.low_confidence_threshold": (("more aggressive",), ("\u66f4\u6fc0\u8fdb",)),
        }
        for path, (markers_en, markers_zh) in semantic_markers.items():
            with self.subTest(path=path):
                for marker in markers_en:
                    self.assertIn(marker, by_path[path]["description"])
                for marker in markers_zh:
                    self.assertIn(marker, by_path[path]["description_zh"])

    def test_production_trial_tuning_schema_description_coverage_is_fail_closed(self) -> None:
        with mock.patch.dict(
            "football_tracking.api.service._TRIAL_TUNING_DESCRIPTIONS",
            {"unsupported.path": ("Unsupported.", "\u4e0d\u652f\u6301\u3002")},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "description coverage mismatch"):
                self.service.get_trial_tuning_schema()

    def write_video(self, relative_path: str) -> Path:
        path = self.repo_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        writer = cv2.VideoWriter(
            str(path),
            cv2.VideoWriter_fourcc(*"MJPG"),
            6.0,
            (640, 360),
        )
        if not writer.isOpened():
            self.skipTest("OpenCV video writer is unavailable in this environment.")
        for frame_index in range(12):
            frame = np.zeros((360, 640, 3), dtype=np.uint8)
            cv2.rectangle(frame, (70, 72), (580, 308), (10, 150 + frame_index * 6, 10), thickness=-1)
            writer.write(frame)
        writer.release()
        return path

    def write_wide_video(self, relative_path: str) -> Path:
        path = self.repo_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        writer = cv2.VideoWriter(
            str(path),
            cv2.VideoWriter_fourcc(*"MJPG"),
            6.0,
            (1280, 360),
        )
        if not writer.isOpened():
            self.skipTest("OpenCV video writer is unavailable in this environment.")
        polygon = np.array([[180, 78], [1100, 74], [1238, 340], [42, 344]], dtype=np.int32)
        for frame_index in range(12):
            frame = np.zeros((360, 1280, 3), dtype=np.uint8)
            cv2.fillPoly(frame, [polygon], (8, 150 + frame_index * 5, 8))
            writer.write(frame)
        writer.release()
        return path

    def write_quality_video(self, relative_path: str, *, poor: bool = False) -> Path:
        path = self.repo_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        writer = cv2.VideoWriter(
            str(path),
            cv2.VideoWriter_fourcc(*"MJPG"),
            8.0,
            (640, 360),
        )
        if not writer.isOpened():
            self.skipTest("OpenCV video writer is unavailable in this environment.")
        field_polygon = np.array([[54, 70], [586, 68], [632, 332], [8, 334]], dtype=np.int32)
        for frame_index in range(18):
            frame = np.zeros((360, 640, 3), dtype=np.uint8)
            if poor:
                shift = frame_index * 9
                dim_polygon = np.array(
                    [[170 + shift, 132], [470 + shift, 132], [500 + shift, 250], [140 + shift, 250]],
                    dtype=np.int32,
                )
                cv2.fillPoly(frame, [dim_polygon], (3, 18, 3))
                frame = cv2.GaussianBlur(frame, (31, 31), 0)
            else:
                cv2.fillPoly(frame, [field_polygon], (20, 145, 20))
                cv2.polylines(frame, [field_polygon], isClosed=True, color=(235, 235, 235), thickness=3)
                cv2.line(frame, (320, 78), (320, 326), (230, 230, 230), thickness=2)
                cv2.circle(frame, (320, 200), 48, (230, 230, 230), thickness=2)
                cv2.circle(frame, (250 + frame_index, 190), 6, (245, 245, 245), thickness=-1)
            writer.write(frame)
        writer.release()
        return path

    def write_neutral_field_video(self, relative_path: str) -> Path:
        path = self.repo_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        writer = cv2.VideoWriter(
            str(path),
            cv2.VideoWriter_fourcc(*"MJPG"),
            8.0,
            (640, 360),
        )
        if not writer.isOpened():
            self.skipTest("OpenCV video writer is unavailable in this environment.")
        field_polygon = np.array([[54, 70], [586, 68], [632, 332], [8, 334]], dtype=np.int32)
        for frame_index in range(18):
            frame = np.full((360, 640, 3), 28, dtype=np.uint8)
            cv2.fillPoly(frame, [field_polygon], (130, 130, 130))
            cv2.polylines(frame, [field_polygon], isClosed=True, color=(235, 235, 235), thickness=3)
            cv2.line(frame, (320, 78), (320, 326), (230, 230, 230), thickness=2)
            cv2.circle(frame, (250 + frame_index, 190), 6, (245, 245, 245), thickness=-1)
            writer.write(frame)
        writer.release()
        return path

    def create_output_bundle(self, folder_name: str) -> Path:
        output_dir = self.repo_root / "outputs" / folder_name
        output_dir.mkdir(parents=True, exist_ok=True)
        self.write_text(f"outputs/{folder_name}/annotated.cleaned.mp4", "fake mp4")
        self.write_text(f"outputs/{folder_name}/follow_cam.mp4", "fake follow cam")
        self.write_csv(
            f"outputs/{folder_name}/ball_track.csv",
            [
                {"Frame": 0, "X": 10, "Y": 20, "Confidence": "0.9000", "Status": "Detected"},
                {"Frame": 1, "X": 15, "Y": 25, "Confidence": "0.5000", "Status": "Predicted"},
                {"Frame": 2, "X": "", "Y": "", "Confidence": "0.0000", "Status": "Lost"},
            ],
        )
        self.write_csv(
            f"outputs/{folder_name}/ball_track.cleaned.csv",
            [
                {"Frame": 0, "X": 10, "Y": 20, "Confidence": "0.9000", "Status": "Detected"},
                {"Frame": 1, "X": 15, "Y": 25, "Confidence": "0.9000", "Status": "Detected"},
                {"Frame": 2, "X": "", "Y": "", "Confidence": "0.0000", "Status": "Lost"},
            ],
        )
        self.write_csv(
            f"outputs/{folder_name}/camera_path.csv",
            [
                {"frame": 0, "center_x": 100, "center_y": 200},
                {"frame": 1, "center_x": 120, "center_y": 210},
            ],
        )
        self.write_json(
            f"outputs/{folder_name}/cleanup_report.json",
            {
                "scrubbed_frame_count": 1,
                "scrubbed_segment_count": 1,
                "actions": [{"frame": 2, "action": "scrub"}],
            },
        )
        self.write_json(
            f"outputs/{folder_name}/follow_cam_report.json",
            {
                "track_source": "cleaned",
                "target_resolution": [1920, 1080],
                "mean_crop_height": 1015.0,
                "status_counts": {"Detected": 2, "Lost": 1},
            },
        )
        self.write_json(
            f"outputs/{folder_name}/ball_audit.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-01-01T00:00:00+00:00",
                "summary": {
                    "frame_count": 3,
                    "source_count": 2,
                    "tracklet_count": 2,
                    "suspicious_tracklet_count": 0,
                    "review_event_count": 0,
                    "lost_gap_count": 0,
                    "max_step_px": None,
                },
                "sources": [],
                "tracklets": [],
                "review_events": [],
            },
        )
        self.write_json(
            f"outputs/{folder_name}/ai_review_triggers.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-01-01T00:00:00+00:00",
                "decision": {
                    "needs_ai_review": True,
                    "priority": "medium",
                    "reason": "medium_priority_triggers",
                    "trigger_count": 1,
                    "recommended_review_windows": [{"start_frame": 2, "end_frame": 2, "reason": "postprocess_action"}],
                },
                "triggers": [
                    {
                        "id": "event:0:postprocess_action:2-2",
                        "type": "postprocess_action",
                        "priority": "medium",
                        "source": "postprocess",
                        "start_frame": 2,
                        "end_frame": 2,
                        "frame_count": 1,
                        "reason": "scrub",
                        "evidence": {"action": "scrub"},
                    }
                ],
                "summary": {
                    "counts_by_type": {"postprocess_action": 1},
                    "counts_by_priority": {"medium": 1},
                    "max_trigger_priority": "medium",
                },
            },
        )
        self.write_json(
            f"outputs/{folder_name}/event_candidates.json",
            {
                "schema_version": "1.0",
                "source": {"name": "cleaned", "path": "ball_track.cleaned.csv", "row_count": 3},
                "summary": {
                    "frame_count": 3,
                    "detected_frame_count": 2,
                    "candidate_count": 1,
                    "counts_by_type": {"shot_candidate": 1},
                    "min_frame": 0,
                    "max_frame": 2,
                },
                "candidates": [
                    {
                        "id": "cleaned:shot_candidate:0-1",
                        "type": "shot_candidate",
                        "label": "candidate",
                        "start_frame": 0,
                        "end_frame": 1,
                        "frame_count": 2,
                        "score": 0.62,
                        "reason": "Sustained ball track contains a speed burst.",
                        "core_window": {"start_frame": 0, "end_frame": 1},
                        "render_window": {"start_frame": 0, "end_frame": 7},
                        "buffer_policy": {
                            "fps": 6.0,
                            "fps_source": "test_fixture",
                            "pre_buffer_seconds": 0.75,
                            "post_buffer_seconds": 4.5,
                            "pre_buffer_frames": 4,
                            "post_buffer_frames": 27,
                            "min_post_event_frames": 27,
                            "min_tail_frames": 27,
                        },
                        "evidence": {
                            "max_speed_px_per_frame": 35.0,
                            "mean_confidence": 0.9,
                            "goal_side": None,
                        },
                    }
                ],
            },
        )
        self.write_json(
            f"outputs/{folder_name}/player_tracks.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-01-01T00:00:00+00:00",
                "source": {
                    "path": "player_detections.jsonl",
                    "status": "loaded",
                    "detection_count": 2,
                    "malformed_line_count": 0,
                },
                "summary": {
                    "frame_count": 2,
                    "detection_count": 2,
                    "track_count": 1,
                    "active_track_count": 1,
                    "mean_track_length": 2.0,
                    "longest_track_length": 2,
                    "teams": {"home": 1},
                },
                "tracks": [
                    {
                        "id": "P001",
                        "start_frame": 0,
                        "end_frame": 1,
                        "length": 2,
                        "team": "home",
                        "mean_confidence": 0.85,
                        "first_foot_point": {"x": 10.0, "y": 50.0},
                        "last_foot_point": {"x": 12.0, "y": 50.0},
                        "max_step_px": 2.0,
                        "samples": [
                            {
                                "frame": 0,
                                "bbox": [0.0, 0.0, 20.0, 50.0],
                                "foot_point": {"x": 10.0, "y": 50.0},
                                "confidence": 0.9,
                                "label": "person",
                                "team": "home",
                            },
                            {
                                "frame": 1,
                                "bbox": [2.0, 0.0, 22.0, 50.0],
                                "foot_point": {"x": 12.0, "y": 50.0},
                                "confidence": 0.8,
                                "label": "person",
                                "team": "home",
                            },
                        ],
                    }
                ],
            },
        )
        self.write_text(
            f"outputs/{folder_name}/player_detections.jsonl",
            "\n".join(
                [
                    json.dumps(
                        {
                            "frame": 0,
                            "bbox": [0.0, 0.0, 20.0, 50.0],
                            "confidence": 0.9,
                            "label": "person",
                            "team": "home",
                        }
                    ),
                    json.dumps(
                        {
                            "frame": 1,
                            "bbox": [2.0, 0.0, 22.0, 50.0],
                            "confidence": 0.8,
                            "label": "person",
                            "team": "home",
                        }
                    ),
                ]
            )
            + "\n",
        )
        return output_dir

    def write_temporal_chunk_artifacts(self, folder_name: str) -> None:
        self.write_json(
            f"outputs/{folder_name}/temporal_chunks_report.json",
            {
                "chunk_count": 2,
                "frame_count": 3,
                "chunks_root_name": "chunks",
                "chunks": [
                    {
                        "index": 0,
                        "name": "chunk_0000",
                        "start_frame": 0,
                        "end_frame": 2,
                        "core_start_frame": 0,
                        "core_end_frame": 1,
                    },
                    {
                        "index": 1,
                        "name": "chunk_0001",
                        "start_frame": 1,
                        "end_frame": 3,
                        "core_start_frame": 2,
                        "core_end_frame": 2,
                    },
                ],
                "boundary_events": [{"frame": 1}],
                "execution": {
                    "status": "succeeded",
                    "mode": "subprocess",
                    "requested_workers": 2,
                    "effective_workers": 2,
                },
                "stitch": {"status": "succeeded"},
            },
        )
        self.write_csv(
            f"outputs/{folder_name}/chunks/chunk_0000/ball_track.csv",
            [
                {"Frame": 0, "X": 10, "Y": 20, "Confidence": "0.9000", "Status": "Detected"},
                {"Frame": 1, "X": 11, "Y": 20, "Confidence": "0.9000", "Status": "Detected"},
            ],
        )
        self.write_text(
            f"outputs/{folder_name}/chunks/chunk_0000/debug.jsonl",
            json.dumps({"frame": 0, "candidates": []}) + "\n",
        )
        self.write_text(
            f"outputs/{folder_name}/chunks/chunk_0000/worker.stdout.log",
            "chunk complete\n",
        )
        self.write_json(
            f"outputs/{folder_name}/chunks/chunk_0000/tracking_contract.v2.json",
            {
                "schema_version": "2.0",
                "generated_at": "2026-01-01T00:00:00+00:00",
                "summary": {},
                "frames": [],
                "candidates": [],
                "classifications": [],
                "decisions": [],
                "validation_errors": [],
            },
        )
        self.write_text(
            f"outputs/{folder_name}/chunks/chunk_0000/frames/frame_000001.jpg",
            "frame image placeholder",
        )

    def test_list_input_videos_filters_supported_suffixes(self) -> None:
        catalog = self.service.list_input_videos()

        self.assertEqual(self.repo_root.joinpath("data").resolve().as_posix(), Path(catalog["root_dir"]).as_posix())
        self.assertEqual(["clip.mov", "input.mp4"], [item["name"] for item in catalog["videos"]])
        self.assertTrue(all(item["path"].endswith((".mov", ".mp4")) for item in catalog["videos"]))

    def test_derive_config_writes_generated_yaml(self) -> None:
        derived = self.service.derive_config(
            base_config_name="default.yaml",
            output_name="../unsafe_name",
            patch={
                "follow_cam": {
                    "zoom_out_confirm_frames": 6,
                }
            },
        )

        self.assertEqual("generated/unsafe_name.yaml", derived["name"])
        generated_path = self.repo_root / "config" / "generated" / "unsafe_name.yaml"
        self.assertTrue(generated_path.exists())
        generated_raw = yaml.safe_load(generated_path.read_text(encoding="utf-8"))
        self.assertEqual(6, generated_raw["follow_cam"]["zoom_out_confirm_frames"])

    def test_list_configs_includes_created_at(self) -> None:
        configs = self.service.list_configs()

        default_config = next(item for item in configs if item["name"] == "default.yaml")
        self.assertIn("created_at", default_config)
        self.assertTrue(default_config["created_at"].endswith("+00:00"))

    def test_list_configs_prefers_embedded_created_at_before_file_timestamp(self) -> None:
        self.write_yaml(
            "config/embedded_time.yaml",
            {
                **build_sample_config("./outputs/embedded_time"),
                "metadata": {
                    "created_at": "2024-01-02T03:04:05Z",
                },
            },
        )

        configs = self.service.list_configs()

        embedded = next(item for item in configs if item["name"] == "embedded_time.yaml")
        self.assertEqual("2024-01-02T03:04:05+00:00", embedded["created_at"])

    def test_suggest_field_setup_returns_preview_and_config_patch(self) -> None:
        video_path = self.write_video("data/field_preview.avi")

        suggestion = self.service.suggest_field_setup(str(video_path))

        self.assertTrue(suggestion["preview_data_url"].startswith("data:image/jpeg;base64,"))
        self.assertIn(suggestion["confidence"], {"detected", "fallback"})
        self.assertEqual(640, suggestion["frame_width"])
        self.assertEqual(360, suggestion["frame_height"])
        self.assertEqual(4, len(suggestion["preview_bounds"]))
        self.assertEqual(9, len(suggestion["field_polygon"]))
        self.assertEqual(9, len(suggestion["expanded_polygon"]))
        field_roi = suggestion["field_roi"]
        expanded_roi = suggestion["expanded_roi"]
        self.assertLess(field_roi[0], field_roi[2])
        self.assertLess(field_roi[1], field_roi[3])
        self.assertLessEqual(expanded_roi[0], field_roi[0])
        self.assertGreaterEqual(expanded_roi[2], field_roi[2])
        self.assertEqual(list(expanded_roi), suggestion["config_patch"]["filtering"]["roi"])
        self.assertEqual(9, len(suggestion["config_patch"]["scene_bias"]["ground_zones"][0]["points"]))
        calibration = suggestion["calibration"]
        self.assertIsNotNone(calibration)
        self.assertEqual(4, len(calibration["image_points"]))
        self.assertEqual(4, len(calibration["pitch_points"]))
        self.assertEqual(3, len(calibration["image_to_pitch_matrix"]))
        self.assertEqual(3, len(calibration["pitch_to_image_matrix"]))
        self.assertEqual({"length_m": 105.0, "width_m": 68.0}, calibration["pitch_dimensions"])
        self.assertEqual(f"{suggestion['source']}:field-polygon-corners", calibration["source"])
        self.assertEqual("estimated" if suggestion["confidence"] == "detected" else "low", calibration["confidence"])
        self.assertEqual(list(suggestion["field_polygon"][0]), calibration["image_points"][0])

    def test_field_green_heuristic_clamps_real_wide_frame_points_inside_image(self) -> None:
        frame_width = 5120
        frame_height = 1440
        green_frame = np.full((frame_height, frame_width, 3), (0, 128, 0), dtype=np.uint8)

        polygon, _, detected = self.service._detect_field_polygon(
            green_frame,
            (0, 0, frame_width, frame_height),
        )
        expanded_polygon = self.service._expand_polygon(
            polygon,
            frame_width=frame_width,
            frame_height=frame_height,
            scale_x=1.08,
            scale_y=1.10,
        )

        self.assertTrue(detected)
        self.assertEqual((5119, 1382), polygon[-2])
        self.assertTrue(
            all(
                isinstance(x, int) and isinstance(y, int) and 0 <= x < frame_width and 0 <= y < frame_height
                for suggested_polygon in (polygon, expanded_polygon)
                for x, y in suggested_polygon
            )
        )

    def test_mask_row_span_accepts_opencv_n_by_two_find_non_zero_shape(self) -> None:
        mask = np.ones((8, 12), dtype=np.uint8)
        points = np.array([[1, 0], [4, 1], [3, 2]], dtype=np.int32)

        with mock.patch("football_tracking.api.service.cv2.findNonZero", return_value=points):
            span = self.service._mask_row_span(mask, 2, 8, y_center=3, band_height=2)

        self.assertEqual((3, 6, 3), span)

    def test_estimate_upper_field_contour_accepts_opencv_n_by_two_find_non_zero_shape(self) -> None:
        mask = np.ones((100, 200), dtype=np.uint8)
        points = np.array([[1, 5], [4, 10], [3, 15]], dtype=np.int32)

        with mock.patch("football_tracking.api.service.cv2.findNonZero", return_value=points):
            contour = self.service._estimate_upper_field_contour(mask, (10, 20, 190, 90), point_count=3)

        self.assertEqual([(11, 26), (100, 26), (176, 26)], contour)

    def test_capture_field_preview_returns_fixed_preview_frame(self) -> None:
        video_path = self.write_video("data/preview_only.avi")

        preview = self.service.capture_field_preview(str(video_path))

        self.assertTrue(preview["preview_data_url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(640, preview["frame_width"])
        self.assertEqual(360, preview["frame_height"])
        self.assertGreaterEqual(preview["frame_index"], 0)
        self.assertEqual(2, preview["sample_index"])
        self.assertEqual(3, preview["sample_count"])

    def test_capture_field_preview_can_select_specific_sample(self) -> None:
        video_path = self.write_video("data/preview_cycle.avi")

        preview_first = self.service.capture_field_preview(str(video_path), sample_index=1)
        preview_last = self.service.capture_field_preview(str(video_path), sample_index=3)

        self.assertEqual(1, preview_first["sample_index"])
        self.assertEqual(3, preview_last["sample_index"])
        self.assertEqual(3, preview_first["sample_count"])
        self.assertEqual(3, preview_last["sample_count"])
        self.assertNotEqual(preview_first["frame_index"], preview_last["frame_index"])

    def test_suggest_field_setup_prefers_existing_config_polygon(self) -> None:
        video_path = self.write_video("data/config_preview.avi")
        self.write_yaml(
            "config/polygon.yaml",
            {
                **build_sample_config(),
                "scene_bias": {
                    "enabled": True,
                    "ground_zones": [
                        {
                            "name": "main_pitch",
                            "points": [[32, 96], [608, 92], [632, 340], [12, 344]],
                        }
                    ],
                    "positive_rois": [
                        {
                            "name": "main_pitch_buffer",
                            "points": [[8, 80], [632, 80], [640, 356], [0, 356]],
                        }
                    ],
                },
            },
        )

        suggestion = self.service.suggest_field_setup(str(video_path), config_name="polygon.yaml")

        self.assertEqual("config", suggestion["confidence"])
        self.assertEqual("config:polygon.yaml", suggestion["source"])
        self.assertEqual((32, 96), suggestion["field_polygon"][0])
        self.assertEqual((8, 80), suggestion["expanded_polygon"][0])
        self.assertEqual(
            [[32.0, 96.0], [608.0, 92.0], [632.0, 340.0], [12.0, 344.0]],
            suggestion["calibration"]["image_points"],
        )
        self.assertEqual("config", suggestion["calibration"]["confidence"])
        self.assertEqual("config:polygon.yaml:field-polygon-corners", suggestion["calibration"]["source"])
        preview_image = self.decode_preview_image(suggestion["preview_data_url"])
        self.assertLessEqual(preview_image.shape[1], 1600)
        self.assertAlmostEqual(640 / 360, preview_image.shape[1] / preview_image.shape[0], places=2)

    def test_suggest_field_setup_keeps_full_frame_preview_for_wide_video(self) -> None:
        video_path = self.write_wide_video("data/fisheye_preview.avi")

        suggestion = self.service.suggest_field_setup(str(video_path))

        self.assertEqual((0, 0, 1280, 360), suggestion["preview_bounds"])
        self.assertEqual(9, len(suggestion["field_polygon"]))
        self.assertLess(suggestion["field_polygon"][3][1], suggestion["field_polygon"][0][1])
        self.assertLess(suggestion["field_polygon"][3][1], suggestion["field_polygon"][6][1])
        self.assertGreater(suggestion["field_polygon"][7][1], suggestion["field_polygon"][3][1])

    def test_check_input_quality_passes_good_synthetic_video(self) -> None:
        video_path = self.write_quality_video("data/good_quality.avi")
        self.write_yaml(
            "config/quality_polygon.yaml",
            {
                **build_sample_config(),
                "scene_bias": {
                    "enabled": True,
                    "ground_zones": [
                        {
                            "name": "main_pitch",
                            "points": [[54, 70], [586, 68], [632, 332], [8, 334]],
                        }
                    ],
                },
            },
        )
        if not hasattr(self.service, "check_input_quality"):
            self.fail("ApiService.check_input_quality is missing")

        quality = self.service.check_input_quality(str(video_path), config_name="quality_polygon.yaml")

        self.assertEqual(str(video_path.resolve()), quality["input_video"])
        self.assertEqual(640, quality["frame_width"])
        self.assertEqual(360, quality["frame_height"])
        self.assertEqual(3, quality["sample_count"])
        self.assertGreaterEqual(quality["overall_score"], 0.75)
        self.assertEqual("pass", quality["overall_status"])
        checks = {check["key"]: check for check in quality["checks"]}
        self.assertEqual(
            {"brightness", "blur", "field_visibility", "camera_stability", "calibration"},
            set(checks),
        )
        self.assertEqual("pass", checks["calibration"]["status"])
        self.assertEqual("config", checks["calibration"]["value"])
        self.assertIn("Proceed with a normal tracking run.", quality["recommendations"])

    def test_check_input_quality_fails_poor_synthetic_video(self) -> None:
        video_path = self.write_quality_video("data/poor_quality.avi", poor=True)
        if not hasattr(self.service, "check_input_quality"):
            self.fail("ApiService.check_input_quality is missing")

        quality = self.service.check_input_quality(str(video_path))

        self.assertEqual("fail", quality["overall_status"])
        self.assertLess(quality["overall_score"], 0.45)
        checks = {check["key"]: check for check in quality["checks"]}
        self.assertEqual("fail", checks["brightness"]["status"])
        self.assertEqual("fail", checks["blur"]["status"])
        self.assertEqual("fail", checks["field_visibility"]["status"])
        self.assertTrue(any("light" in recommendation.lower() for recommendation in quality["recommendations"]))

    def test_check_input_quality_uses_config_polygon_for_field_visibility(self) -> None:
        video_path = self.write_neutral_field_video("data/non_green_quality.avi")
        self.write_yaml(
            "config/non_green_quality.yaml",
            {
                **build_sample_config(),
                "scene_bias": {
                    "enabled": True,
                    "ground_zones": [
                        {
                            "name": "main_pitch",
                            "points": [[54, 70], [586, 68], [632, 332], [8, 334]],
                        }
                    ],
                },
            },
        )

        quality = self.service.check_input_quality(str(video_path), config_name="non_green_quality.yaml")

        checks = {check["key"]: check for check in quality["checks"]}
        self.assertEqual("pass", checks["field_visibility"]["status"])
        self.assertEqual("config", checks["calibration"]["value"])

    def test_quality_check_route_reports_missing_input_video(self) -> None:
        if not hasattr(input_routes, "check_input_quality"):
            self.fail("inputs.check_input_quality route is missing")

        with self.assertRaises(HTTPException) as raised:
            input_routes.check_input_quality(
                SimpleNamespace(input_video=str((self.repo_root / "data" / "missing.mp4").resolve()), config_name=None),
                service=self.service,
            )

        self.assertEqual(404, raised.exception.status_code)

    def test_quality_check_route_reports_unreadable_input_video(self) -> None:
        if not hasattr(input_routes, "check_input_quality"):
            self.fail("inputs.check_input_quality route is missing")

        with self.assertRaises(HTTPException) as raised:
            input_routes.check_input_quality(
                SimpleNamespace(input_video=str((self.repo_root / "data" / "ignore.txt").resolve()), config_name=None),
                service=self.service,
            )

        self.assertEqual(400, raised.exception.status_code)

    def test_create_app_registers_quality_check_route(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        route_paths = {route.path for route in app.routes}

        self.assertIn("/api/v1/inputs/quality-check", route_paths)

    def test_create_run_route_reports_value_error_as_bad_request(self) -> None:
        class BadRequestService:
            def create_run(self, request):
                raise ValueError("bad request")

        with self.assertRaises(HTTPException) as raised:
            run_routes.create_run(
                CreateRunRequest(config_name="default.yaml"),
                service=BadRequestService(),  # type: ignore[arg-type]
            )

        self.assertEqual(400, raised.exception.status_code)

    def test_quality_check_route_uses_service_response(self) -> None:
        if not hasattr(input_routes, "check_input_quality"):
            self.fail("inputs.check_input_quality route is missing")

        response = input_routes.check_input_quality(
            SimpleNamespace(input_video="video.mp4", config_name="default.yaml"),
            service=mock.Mock(
                check_input_quality=mock.Mock(
                    return_value={
                        "input_video": "video.mp4",
                        "frame_width": 640,
                        "frame_height": 360,
                        "sample_count": 3,
                        "overall_score": 0.8,
                        "overall_status": "pass",
                        "checks": [],
                        "recommendations": ["Proceed with a normal tracking run."],
                    }
                )
            ),
        )

        self.assertEqual("pass", response.overall_status)
        self.assertEqual("video.mp4", response.input_video)

    def test_sample_video_frames_uses_warmup_before_target_seek(self) -> None:
        class FakeCapture:
            def __init__(self) -> None:
                self.current = 0
                self.set_calls: list[int] = []

            def isOpened(self) -> bool:
                return True

            def get(self, prop: int) -> float:
                if prop == cv2.CAP_PROP_FPS:
                    return 20.0
                if prop == cv2.CAP_PROP_FRAME_COUNT:
                    return 100.0
                return 0.0

            def set(self, prop: int, value: float) -> bool:
                if prop == cv2.CAP_PROP_POS_FRAMES:
                    self.current = int(value)
                    self.set_calls.append(int(value))
                return True

            def read(self) -> tuple[bool, np.ndarray]:
                frame = np.full((8, 12, 3), self.current % 255, dtype=np.uint8)
                self.current += 1
                return True, frame

            def release(self) -> None:
                return None

        fake_capture = FakeCapture()

        with mock.patch("football_tracking.api.service.cv2.VideoCapture", return_value=fake_capture):
            samples = self.service._sample_video_frames(Path("dummy.mp4"))

        self.assertEqual(3, len(samples))
        self.assertEqual([0, 2, 33], fake_capture.set_calls)
        self.assertEqual([18, 50, 81], [sample["frame_index"] for sample in samples])

    def test_materialize_run_config_writes_generated_patch_file(self) -> None:
        config_path, relative_name = self.service._resolve_config_path("default.yaml")

        materialized_path, materialized_name, _ = self.service._materialize_run_config(
            base_config_path=config_path,
            base_config_name=relative_name,
            run_id="run_demo1234",
            patch={"filtering": {"roi": [10, 20, 300, 320]}},
            suffix="field_setup",
        )

        self.assertTrue(materialized_path.exists())
        self.assertEqual("generated/default_field_setup_run_demo1234.yaml", materialized_name)
        generated_raw = yaml.safe_load(materialized_path.read_text(encoding="utf-8"))
        self.assertEqual([10, 20, 300, 320], generated_raw["filtering"]["roi"])
        resolved = load_config(materialized_path)
        self.assertEqual((self.repo_root / "data" / "input.mp4").resolve().as_posix(), resolved.input_video.as_posix())

    def test_list_runs_discovers_output_dirs_and_summarizes_stats(self) -> None:
        self.create_output_bundle("kept_baseline")

        runs = self.service.list_runs()

        self.assertEqual(1, len(runs))
        run = runs[0]
        self.assertEqual("scan_kept_baseline", run["run_id"])
        self.assertEqual("default.yaml", run["config_name"])
        self.assertIsNotNone(run["completed_at"])
        self.assertEqual(3, run["stats"]["raw"]["frame_count"])
        self.assertEqual(2, run["stats"]["cleaned"]["detected"])
        self.assertEqual("cleaned", run["stats"]["follow_cam"]["track_source"])
        self.assertEqual(2, run["stats"]["ball_audit"]["tracklet_count"])
        self.assertEqual("medium", run["stats"]["ai_review_triggers"]["priority"])
        self.assertEqual(1, run["stats"]["event_candidates"]["candidate_count"])
        self.assertEqual(1, run["stats"]["player_tracks"]["track_count"])
        self.assertIn("follow_cam.mp4", {artifact["name"] for artifact in run["artifacts"]})
        output_dir = self.repo_root / "outputs" / "kept_baseline"
        self.assertFalse((output_dir / "run_manifest.json").exists())
        self.assertFalse((output_dir / "metrics_report.json").exists())

    def test_run_responses_include_ai_candidate_lifecycle_summary(self) -> None:
        self.create_output_bundle("candidate_lifecycle_baseline")
        self.write_json(
            "outputs/candidate_lifecycle_baseline/ai_improvement_report.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-06-23T00:00:00+00:00",
                "summary": {"status": "needs_rerun"},
                "improvements": [
                    {
                        "id": "imp_lifecycle",
                        "candidate_id": "candidate-lifecycle",
                        "recommended_action": "targeted_rerun",
                        "rerun_scope": {"start_frame": 10, "end_frame": 20},
                    }
                ],
            },
        )

        run = self.service.list_runs()[0]
        route_response = run_routes.get_run(run["run_id"], service=self.service)

        self.assertEqual("proposed", run["ai_candidate_lifecycle"]["summary"]["stage"])
        self.assertEqual("proposed", run["stats"]["ai_candidate_lifecycle"]["stage"])
        self.assertEqual("proposed", route_response.ai_candidate_lifecycle.summary.stage)
        self.assertEqual("candidate-lifecycle", route_response.ai_candidate_lifecycle.candidates[0].candidate_id)

    def test_list_runs_collects_ai_candidate_lifecycle_once_per_run(self) -> None:
        self.create_output_bundle("candidate_lifecycle_single_scan")
        self.write_json(
            "outputs/candidate_lifecycle_single_scan/ai_improvement_report.json",
            {
                "schema_version": "1.0",
                "improvements": [
                    {
                        "id": "imp_lifecycle",
                        "candidate_id": "candidate-lifecycle",
                        "recommended_action": "targeted_rerun",
                    }
                ],
            },
        )
        original = self.service._collect_ai_candidate_lifecycle
        call_count = 0

        def counting_collect(output_dir: Path) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            return original(output_dir)

        self.service._collect_ai_candidate_lifecycle = counting_collect  # type: ignore[method-assign]

        runs = self.service.list_runs()

        self.assertEqual(1, len(runs))
        self.assertEqual(1, call_count)
        self.assertEqual("proposed", runs[0]["stats"]["ai_candidate_lifecycle"]["stage"])

    def test_ai_improvement_status_groups_items_and_artifact_contract(self) -> None:
        self.create_output_bundle("ai_status_baseline")

        missing_comparison = {
            "schema_version": "1.0",
            "problem_type": "missing_ball",
            "candidate_id": "missing-candidate-1",
            "approval_id": "approval_missing",
            "consumed_approval_ids": ["approval_missing"],
            "comparison_report": "ai_candidates/missing_ball/missing-candidate-1/missing_ball_recovery_comparison.json",
            "comparison_status": "pass",
            "promotion_status": "promoted",
            "candidate_artifacts": ["ai_candidates/missing_ball/missing-candidate-1/ball_track.csv"],
            "summary": {"status": "pass"},
        }
        noise_comparison = {
            "schema_version": "1.0",
            "problem_type": "noise",
            "candidate_id": "noise-candidate-1",
            "approval_id": "approval_noise",
            "consumed_approval_ids": ["approval_noise"],
            "comparison_report": "ai_candidates/noise/noise-candidate-1/noise_candidate_comparison.json",
            "comparison_status": "warn",
            "promotion_status": "pending_confirmation",
            "candidate_artifacts": ["ai_candidates/noise/noise-candidate-1/ball_track.cleaned.csv"],
            "summary": {"status": "warn"},
        }
        follow_cam_comparison = {
            "schema_version": "1.0",
            "problem_type": "follow_cam",
            "candidate_id": "follow-cam-1",
            "approval_id": "approval_camera",
            "consumed_approval_ids": ["approval_camera"],
            "comparison_report": "ai_candidates/follow_cam/follow-cam-1/follow_cam_candidate_comparison.json",
            "comparison_status": "pass",
            "promotion_status": "promoted",
            "candidate_artifacts": ["ai_candidates/follow_cam/follow-cam-1/follow_cam.mp4"],
            "summary": {"status": "pass"},
        }
        highlight_comparison = {
            "schema_version": "1.0",
            "problem_type": "highlight",
            "candidate_id": "highlight-candidate-1",
            "approval_id": "approval_highlight",
            "consumed_approval_ids": ["approval_highlight"],
            "comparison_report": "ai_candidates/highlight/highlight-candidate-1/highlight_candidate_comparison.json",
            "comparison_status": "pass",
            "promotion_status": "promoted",
            "candidate_artifacts": [
                "ai_candidates/highlight/highlight-candidate-1/highlight_report.json",
                "ai_candidates/highlight/highlight-candidate-1/highlight.mp4",
            ],
            "summary": {"status": "pass"},
        }
        self.write_json(
            "outputs/ai_status_baseline/ai_improvement_report.json",
            {
                "schema_version": "1.0",
                "summary": {"status": "needs_rerun"},
                "improvements": [
                    {
                        "id": "imp_missing",
                        "problem_type": "missing_ball",
                        "candidate_id": "missing-candidate-1",
                        "recommended_action": "localize_ball_roi",
                        "rerun_scope": {"start_frame": 2049, "end_frame": 2544},
                        "evidence": ["packet_2079"],
                        "confidence": 0.82,
                    },
                    {
                        "id": "imp_noise",
                        "problem_type": "noise",
                        "candidate_id": "noise-candidate-1",
                        "recommended_action": "tighten_noise_filter",
                        "start_frame": 40,
                        "end_frame": 52,
                        "evidence": [{"id": "trigger_noise"}],
                        "confidence": 0.74,
                        "false_positive_class": "foot_confusion",
                    },
                    {
                        "id": "imp_camera",
                        "problem_type": "follow_cam",
                        "candidate_id": "follow-cam-1",
                        "recommended_action": "adjust_follow_cam",
                        "camera_motion_event_id": "camera_event_1",
                        "start_frame": 50,
                        "end_frame": 80,
                        "evidence": [{"id": "camera_event_1"}],
                        "confidence": 0.8,
                    },
                    {
                        "id": "imp_highlight",
                        "problem_type": "highlight",
                        "candidate_id": "highlight-candidate-1",
                        "recommended_action": "render_suggested_highlight",
                        "suggested_window": {"start_frame": 0, "end_frame": 9},
                        "evidence": ["cleaned:shot_candidate:0-1"],
                        "confidence": 0.9,
                    },
                ],
                "highlight_adjustments": [
                    {
                        "candidate_id": "highlight-candidate-1",
                        "current_window": {"start_frame": 0, "end_frame": 7},
                        "suggested_window": {"start_frame": 0, "end_frame": 9},
                        "reason": "Preserve the result tail.",
                        "confidence": 0.9,
                    }
                ],
            },
        )
        self.write_json(
            "outputs/ai_status_baseline/ai_improvement_approved_actions.json",
            {
                "approved_actions": [
                    {
                        "approval_id": "approval_missing",
                        "improvement_id": "imp_missing",
                        "approved_action": "localize_ball_roi",
                    },
                    {
                        "approval_id": "approval_noise",
                        "improvement_id": "imp_noise",
                        "approved_action": "tighten_noise_filter",
                        "false_positive_class": "foot_confusion",
                    },
                    {
                        "approval_id": "approval_camera",
                        "improvement_id": "imp_camera",
                        "approved_action": "adjust_follow_cam",
                    },
                    {
                        "approval_id": "approval_highlight",
                        "improvement_id": "imp_highlight",
                        "approved_action": "render_suggested_highlight",
                        "candidate_id": "highlight-candidate-1",
                    },
                ]
            },
        )
        self.write_json(
            "outputs/ai_status_baseline/stable_ai_improvement_workflow_report.json",
            {"summary": {"status": "completed"}},
        )
        self.write_json("outputs/ai_status_baseline/ai_improvement_quality_gate.json", {"summary": {"status": "warn"}})
        self.write_json("outputs/ai_status_baseline/camera_motion_audit.json", {"summary": {"status": "warn"}})
        self.write_json("outputs/ai_status_baseline/follow_cam_rerender_plan.json", {"requires_tracking_rerun": False})
        self.write_json(
            "outputs/ai_status_baseline/ai_candidate_registry.json",
            {
                "candidates": [
                    missing_comparison,
                    noise_comparison,
                    follow_cam_comparison,
                    highlight_comparison,
                ]
            },
        )
        self.write_json(
            "outputs/ai_status_baseline/final_ai_improvement_artifact_manifest.json",
            {
                "summary": {"status": "pass"},
                "quality_gate_status": {"status": "warn"},
                "final_selected_artifacts": [
                    {
                        "candidate_id": "missing-candidate-1",
                        "path": "final/ball_track.csv",
                        "role": "missing_ball_track",
                    },
                    {"candidate_id": "highlight-candidate-1", "path": "final/highlight.mp4", "role": "highlight_clip"},
                ],
                "comparison_reports": [
                    missing_comparison,
                    noise_comparison,
                    follow_cam_comparison,
                    highlight_comparison,
                ],
            },
        )
        self.write_json(
            "outputs/ai_status_baseline/ai_candidates/missing_ball/missing-candidate-1/missing_ball_recovery_comparison.json",
            missing_comparison,
        )
        self.write_text(
            "outputs/ai_status_baseline/ai_candidates/missing_ball/missing-candidate-1/ball_track.csv", "Frame,X,Y\n"
        )
        self.write_json(
            "outputs/ai_status_baseline/ai_candidates/noise/noise-candidate-1/noise_candidate_comparison.json",
            noise_comparison,
        )
        self.write_json(
            "outputs/ai_status_baseline/ai_candidates/follow_cam/follow-cam-1/follow_cam_candidate_comparison.json",
            follow_cam_comparison,
        )
        self.write_json(
            "outputs/ai_status_baseline/ai_candidates/highlight/highlight-candidate-1/highlight_candidate_comparison.json",
            highlight_comparison,
        )
        self.write_json(
            "outputs/ai_status_baseline/ai_candidates/highlight/highlight-candidate-1/highlight_report.json",
            {"candidate_id": "highlight-candidate-1"},
        )
        self.write_text(
            "outputs/ai_status_baseline/ai_candidates/highlight/highlight-candidate-1/highlight.mp4", "clip"
        )

        status = self.service.get_ai_improvement_status("scan_ai_status_baseline")
        route_response = run_routes.get_ai_improvement_status("scan_ai_status_baseline", service=self.service)

        self.assertEqual("scan_ai_status_baseline", status["run_id"])
        self.assertEqual("pass", status["final_manifest_status"]["status"])
        self.assertEqual(
            ["missing-candidate-1", "highlight-candidate-1"], status["final_selected_artifact_candidate_ids"]
        )
        self.assertEqual(2, len(status["final_selected_artifacts"]))

        groups = status["items_by_problem_type"]
        self.assertEqual({"missing_ball", "noise", "camera_motion", "highlights"}, set(groups))
        missing_item = groups["missing_ball"][0]
        self.assertEqual("imp_missing", missing_item["improvement_id"])
        self.assertEqual("missing-candidate-1", missing_item["candidate_id"])
        self.assertEqual(["approval_missing"], missing_item["approval_ids"])
        self.assertEqual({"start_frame": 2049, "end_frame": 2544}, missing_item["frame_window"])
        self.assertEqual(["packet_2079"], missing_item["evidence_ids"])
        self.assertEqual("localize_ball_roi", missing_item["recommended_action"])
        self.assertEqual("approved", missing_item["approval_status"])
        self.assertEqual(["approval_missing"], missing_item["consumed_approval_ids"])
        self.assertEqual("pass", missing_item["comparison_status"])
        self.assertEqual("promoted", missing_item["promotion_status"])
        self.assertTrue(missing_item["artifact_references"])

        self.assertEqual("foot_confusion", groups["noise"][0]["false_positive_class"])
        self.assertEqual("warn", groups["noise"][0]["comparison_status"])
        self.assertEqual("follow-cam-1", groups["camera_motion"][0]["candidate_id"])
        self.assertEqual("highlight-candidate-1", groups["highlights"][0]["candidate_id"])

        artifacts_by_name = {artifact["name"]: artifact for artifact in status["artifacts"]}
        for name in (
            "stable_ai_improvement_workflow_report.json",
            "ai_improvement_report.json",
            "ai_improvement_quality_gate.json",
            "final_ai_improvement_artifact_manifest.json",
            "camera_motion_audit.json",
            "follow_cam_rerender_plan.json",
            "ai_candidates/missing_ball/missing-candidate-1/missing_ball_recovery_comparison.json",
            "ai_candidates/noise/noise-candidate-1/noise_candidate_comparison.json",
            "ai_candidates/follow_cam/follow-cam-1/follow_cam_candidate_comparison.json",
            "ai_candidates/highlight/highlight-candidate-1/highlight_candidate_comparison.json",
            "ai_candidates/highlight/highlight-candidate-1/highlight_report.json",
            "ai_candidates/highlight/highlight-candidate-1/highlight.mp4",
        ):
            self.assertEqual("available", artifacts_by_name[name]["status"], name)

        self.assertEqual("pass", route_response.final_manifest_status.status)
        self.assertEqual("imp_missing", route_response.items_by_problem_type["missing_ball"][0].improvement_id)

    def test_ai_improvement_status_reports_missing_and_corrupt_artifacts_without_crashing(self) -> None:
        self.create_output_bundle("ai_status_missing")
        self.write_text("outputs/ai_status_missing/ai_improvement_report.json", "{")

        status = self.service.get_ai_improvement_status("scan_ai_status_missing")

        self.assertEqual([], status["items_by_problem_type"]["missing_ball"])
        artifacts_by_name = {artifact["name"]: artifact for artifact in status["artifacts"]}
        self.assertEqual("error", artifacts_by_name["ai_improvement_report.json"]["status"])
        self.assertIn("corrupt", artifacts_by_name["ai_improvement_report.json"]["summary"].lower())
        self.assertEqual("unavailable", artifacts_by_name["ai_improvement_quality_gate.json"]["status"])
        self.assertEqual("unavailable", artifacts_by_name["final_ai_improvement_artifact_manifest.json"]["status"])
        self.assertEqual("unavailable", status["final_manifest_status"]["status"])

    def test_ai_improvement_status_does_not_make_approval_file_executable(self) -> None:
        self.create_output_bundle("ai_status_approval_only")
        self.write_json(
            "outputs/ai_status_approval_only/ai_improvement_approved_actions.json",
            {
                "approved_actions": [
                    {
                        "approval_id": "approval_present",
                        "improvement_id": "imp_present",
                        "approved_action": "localize_ball_roi",
                        "candidate_id": "candidate_present",
                        "rerun_scope": {"start_frame": 10, "end_frame": 20},
                    }
                ]
            },
        )

        status = self.service.get_ai_improvement_status("scan_ai_status_approval_only")

        self.assertEqual("approved", status["items_by_problem_type"]["missing_ball"][0]["approval_status"])
        self.assertEqual("none", status["items_by_problem_type"]["missing_ball"][0]["comparison_status"])
        self.assertEqual("not_promoted", status["items_by_problem_type"]["missing_ball"][0]["promotion_status"])
        with self.assertRaisesRegex(ValueError, "Approved action IDs not found: missing_approval"):
            self.service.create_run(
                {
                    "parent_run_id": "scan_ai_status_approval_only",
                    "approved_action_ids": ["missing_approval"],
                    "output_dir_name": "should_not_execute",
                }
            )

    def test_ai_improvement_status_includes_manifest_only_candidate_outputs(self) -> None:
        self.create_output_bundle("ai_status_manifest_only")
        comparison = {
            "schema_version": "1.0",
            "problem_type": "follow_cam",
            "candidate_id": "follow-cam-manifest-only",
            "approval_id": "approval_camera_manifest",
            "consumed_approval_ids": ["approval_camera_manifest"],
            "comparison_report": "ai_candidates/follow_cam/follow-cam-manifest-only/follow_cam_candidate_comparison.json",
            "comparison_status": "pass",
            "candidate_artifacts": ["ai_candidates/follow_cam/follow-cam-manifest-only/follow_cam.mp4"],
            "summary": {"status": "pass"},
        }
        self.write_json(
            "outputs/ai_status_manifest_only/final_ai_improvement_artifact_manifest.json",
            {
                "schema_version": "1.0",
                "candidate_outputs": [
                    {
                        "candidate_id": "follow-cam-manifest-only",
                        "problem_type": "follow_cam",
                        "path": "ai_candidates/follow_cam/follow-cam-manifest-only/follow_cam.mp4",
                        "candidate_artifacts": ["ai_candidates/follow_cam/follow-cam-manifest-only/follow_cam.mp4"],
                    }
                ],
                "final_selected_artifacts": [
                    {
                        "candidate_id": "follow-cam-manifest-only",
                        "approval_id": "approval_camera_manifest",
                        "problem_type": "follow_cam",
                        "output_role": "follow_cam_video",
                        "path": "ai_candidates/follow_cam/follow-cam-manifest-only/follow_cam.mp4",
                    }
                ],
                "consumed_approvals": [
                    {"approval_id": "approval_camera_manifest", "candidate_id": "follow-cam-manifest-only"}
                ],
                "comparison_reports": [comparison],
                "summary": {"candidate_output_count": 1, "final_artifact_count": 1},
            },
        )
        self.write_json(
            "outputs/ai_status_manifest_only/ai_candidates/follow_cam/follow-cam-manifest-only/follow_cam_candidate_comparison.json",
            comparison,
        )

        status = self.service.get_ai_improvement_status("scan_ai_status_manifest_only")

        self.assertEqual(["follow-cam-manifest-only"], status["final_selected_artifact_candidate_ids"])
        camera_items = status["items_by_problem_type"]["camera_motion"]
        self.assertEqual(1, len(camera_items))
        self.assertEqual("follow-cam-manifest-only", camera_items[0]["candidate_id"])
        self.assertEqual("approval_camera_manifest", camera_items[0]["consumed_approval_ids"][0])
        self.assertEqual("pass", camera_items[0]["comparison_status"])
        self.assertEqual("promoted", camera_items[0]["promotion_status"])

    def test_ai_improvement_status_does_not_leak_outside_artifact_paths(self) -> None:
        self.create_output_bundle("ai_status_outside_artifact")
        outside_file = (self.repo_root / "outside-secret.txt").resolve()
        comparison = {
            "schema_version": "1.0",
            "problem_type": "missing_ball",
            "candidate_id": "unsafe-candidate",
            "comparison_report": str(outside_file),
            "comparison_status": "pass",
            "candidate_artifacts": ["../outside-secret.txt"],
            "summary": {"status": "pass"},
        }
        self.write_json(
            "outputs/ai_status_outside_artifact/final_ai_improvement_artifact_manifest.json",
            {
                "schema_version": "1.0",
                "candidate_outputs": [{"candidate_id": "unsafe-candidate", "problem_type": "missing_ball"}],
                "comparison_reports": [comparison],
            },
        )

        status = self.service.get_ai_improvement_status("scan_ai_status_outside_artifact")

        references = status["items_by_problem_type"]["missing_ball"][0]["artifact_references"]
        self.assertTrue(references)
        self.assertTrue(all(reference["path"] is None for reference in references))
        self.assertTrue(all(reference["status"] == "error" for reference in references))
        self.assertNotIn(str(outside_file), {reference.get("path") for reference in references})

    def test_ai_improvement_status_joins_approval_id_only_actions_to_manifest_candidates(self) -> None:
        self.create_output_bundle("ai_status_approval_id_only")
        comparison = {
            "schema_version": "1.0",
            "problem_type": "missing_ball",
            "candidate_id": "candidate-from-comparison",
            "approval_id": "approval_only",
            "consumed_approval_ids": ["approval_only"],
            "comparison_status": "pass",
            "summary": {"status": "pass"},
        }
        self.write_json(
            "outputs/ai_status_approval_id_only/ai_improvement_report.json",
            {
                "improvements": [
                    {
                        "id": "imp_approval_only",
                        "problem_type": "missing_ball",
                        "recommended_action": "localize_ball_roi",
                        "confidence": 0.7,
                    }
                ]
            },
        )
        self.write_json(
            "outputs/ai_status_approval_id_only/ai_improvement_approved_actions.json",
            {
                "approved_actions": [
                    {
                        "approval_id": "approval_only",
                        "improvement_id": "imp_approval_only",
                        "approved_action": "localize_ball_roi",
                        "rerun_scope": {"start_frame": 10, "end_frame": 20},
                    }
                ]
            },
        )
        self.write_json(
            "outputs/ai_status_approval_id_only/final_ai_improvement_artifact_manifest.json",
            {
                "schema_version": "1.0",
                "candidate_outputs": [{"candidate_id": "candidate-from-comparison", "problem_type": "missing_ball"}],
                "comparison_reports": [comparison],
            },
        )

        status = self.service.get_ai_improvement_status("scan_ai_status_approval_id_only")

        missing_items = status["items_by_problem_type"]["missing_ball"]
        self.assertEqual(1, len(missing_items))
        self.assertEqual("candidate-from-comparison", missing_items[0]["candidate_id"])
        self.assertEqual(["approval_only"], missing_items[0]["approval_ids"])
        self.assertEqual(["approval_only"], missing_items[0]["consumed_approval_ids"])
        self.assertEqual("pass", missing_items[0]["comparison_status"])

    def test_ai_improvement_status_includes_manifest_pending_rejected_and_resolved_items(self) -> None:
        self.create_output_bundle("ai_status_manifest_states")
        self.write_json(
            "outputs/ai_status_manifest_states/final_ai_improvement_artifact_manifest.json",
            {
                "schema_version": "1.0",
                "pending_candidates": [
                    {
                        "candidate_id": "noise-pending",
                        "problem_type": "noise",
                        "approval_id": "approval_noise_pending",
                        "status": "pending_finalization",
                    }
                ],
                "rejected_candidates": [
                    {
                        "candidate_id": "highlight-rejected",
                        "problem_type": "highlight",
                        "approval_ids": ["approval_highlight_rejected"],
                        "status": "rejected",
                    }
                ],
                "unsupported_candidates": [
                    {
                        "approval_id": "approval_camera_unsupported",
                        "problem_type": "follow_cam",
                        "approved_action": "unsupported_camera_action",
                        "reason": "unsupported_candidate_type",
                    }
                ],
                "resolved_noop_candidates": [
                    {
                        "candidate_id": "missing-not-visible",
                        "approval_id": "approval_not_visible",
                        "problem_type": "missing_ball",
                        "status": "resolved_not_visible",
                    }
                ],
            },
        )

        status = self.service.get_ai_improvement_status("scan_ai_status_manifest_states")

        self.assertEqual("pending_confirmation", status["items_by_problem_type"]["noise"][0]["promotion_status"])
        self.assertEqual("rejected", status["items_by_problem_type"]["highlights"][0]["promotion_status"])
        self.assertEqual("blocked", status["items_by_problem_type"]["camera_motion"][0]["promotion_status"])
        self.assertEqual("missing-not-visible", status["items_by_problem_type"]["missing_ball"][0]["candidate_id"])

    def test_ai_improvement_status_does_not_report_approval_id_as_candidate_id(self) -> None:
        self.create_output_bundle("ai_status_manifest_approval_identity")
        self.write_json(
            "outputs/ai_status_manifest_approval_identity/final_ai_improvement_artifact_manifest.json",
            {
                "schema_version": "1.0",
                "pending_candidates": [
                    {
                        "approval_id": "approval_pending_without_candidate",
                        "problem_type": "noise",
                        "status": "pending_finalization",
                    }
                ],
                "comparison_reports": [
                    {
                        "approval_id": "approval_pending_without_candidate",
                        "consumed_approval_ids": ["approval_pending_without_candidate"],
                        "candidate_id": "real-noise-candidate",
                        "problem_type": "noise",
                        "comparison_status": "warn",
                    }
                ],
            },
        )

        status = self.service.get_ai_improvement_status("scan_ai_status_manifest_approval_identity")

        item = status["items_by_problem_type"]["noise"][0]
        self.assertEqual("real-noise-candidate", item["candidate_id"])
        self.assertEqual(["approval_pending_without_candidate"], item["approval_ids"])

    def test_ai_improvement_status_includes_registry_only_candidates(self) -> None:
        self.create_output_bundle("ai_status_registry_only")
        self.write_json(
            "outputs/ai_status_registry_only/ai_candidate_registry.json",
            {
                "candidates": [
                    {
                        "candidate_id": "registry-noise-candidate",
                        "problem_type": "noise",
                        "approval_id": "approval_registry_noise",
                        "consumed_approval_ids": ["approval_registry_noise"],
                        "comparison_status": "warn",
                        "candidate_artifacts": ["ai_candidates/noise/registry-noise-candidate/ball_track.cleaned.csv"],
                        "summary": {"status": "warn"},
                    }
                ]
            },
        )

        status = self.service.get_ai_improvement_status("scan_ai_status_registry_only")

        self.assertEqual(1, len(status["items_by_problem_type"]["noise"]))
        item = status["items_by_problem_type"]["noise"][0]
        self.assertEqual("registry-noise-candidate", item["candidate_id"])
        self.assertEqual(["approval_registry_noise"], item["consumed_approval_ids"])
        self.assertEqual("warn", item["comparison_status"])

    def test_ai_candidate_finalize_promotes_and_refreshes_run_lifecycle(self) -> None:
        output_dir = self.create_output_bundle("candidate_finalize_baseline")
        candidate_dir = output_dir / "ai_candidates" / "missing_ball" / "candidate_api"
        candidate_dir.mkdir(parents=True)
        (candidate_dir / "ball_track.csv").write_text("Frame,X,Y,Status\n1,10,20,Detected\n", encoding="utf-8")
        comparison = {
            "schema_version": "1.0",
            "problem_type": "missing_ball",
            "candidate_id": "candidate_api",
            "candidate": {"id": "candidate_api", "path": "ai_candidates/missing_ball/candidate_api/ball_track.csv"},
            "path": "ai_candidates/missing_ball/candidate_api/missing_ball_recovery_comparison.json",
            "comparison_report": "ai_candidates/missing_ball/candidate_api/missing_ball_recovery_comparison.json",
            "approval_id": "approval_api",
            "consumed_approval_ids": ["approval_api"],
            "candidate_artifacts": ["ai_candidates/missing_ball/candidate_api/ball_track.csv"],
            "summary": {
                "status": "pass",
                "check_count": 1,
                "failed_check_count": 0,
                "warning_count": 0,
                "unavailable_count": 0,
            },
            "checks": [{"name": "comparison", "status": "pass"}],
        }
        self.write_json(
            "outputs/candidate_finalize_baseline/ai_candidates/missing_ball/candidate_api/missing_ball_recovery_comparison.json",
            comparison,
        )
        write_final_artifact_manifest(
            output_dir,
            baseline_output={"path": "ball_track.csv"},
            candidate_outputs=[
                {
                    "id": "candidate_api",
                    "candidate_id": "candidate_api",
                    "problem_type": "missing_ball",
                    "path": "ai_candidates/missing_ball/candidate_api",
                    "candidate_artifacts": ["ai_candidates/missing_ball/candidate_api/ball_track.csv"],
                }
            ],
            final_artifacts=[],
            consumed_approvals=[{"approval_id": "approval_api", "candidate_id": "candidate_api"}],
            comparison_reports=[comparison],
        )
        self.service._write_registry(
            {
                "runs": [
                    {
                        "run_id": "run_finalize",
                        "source": "test",
                        "status": "completed",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "output_dir": str(output_dir),
                        "modules_enabled": {},
                    }
                ]
            }
        )

        response = self.service.ai_candidate_finalize(
            run_id="run_finalize",
            problem_type="missing_ball",
            candidate_id="candidate_api",
            approval_id="approval_api",
            decision="promote",
            output_role="missing_ball_track",
            note="API operator promotion",
        )
        run = self.service.get_run("run_finalize")

        self.assertEqual("candidate_api", response["manifest"]["final_selected_artifacts"][0]["candidate_id"])
        self.assertEqual("promoted", response["lifecycle"]["summary"]["promotion_status"])
        self.assertEqual("promoted", run["ai_candidate_lifecycle"]["summary"]["promotion_status"])
        self.assertEqual("promoted", run["stats"]["ai_candidate_lifecycle"]["promotion_status"])

    def test_run_discovery_and_registry_reject_directory_link_escapes(self) -> None:
        external_dir = self.repo_root / "outside_outputs"
        external_dir.mkdir()
        secret = external_dir / "secret.txt"
        secret.write_text("outside-secret", encoding="utf-8")
        links = [
            self.repo_root / "outputs" / "junction_legacy",
            self.repo_root / "outputs" / "api_runs" / "junction_api",
            self.repo_root / "outputs" / "runs" / "safe_group" / "junction_run",
            self.repo_root / "outputs" / "runs" / "junction_input_group",
            self.repo_root / "outputs" / "runs" / "input",
        ]
        created_links: list[Path] = []
        try:
            for link in links:
                self.create_directory_link(link, external_dir)
                created_links.append(link)

            runs = self.service.list_runs()
            self.assertFalse(any(Path(run["output_dir"]).resolve() == external_dir.resolve() for run in runs))
            with self.assertRaisesRegex(RuntimeError, "link or reparse"):
                self.service._build_run_output_dir(
                    run_id="unsafe-new-run",
                    input_video=self.repo_root / "data" / "input.mp4",
                )

            unsafe_run = {
                "run_id": "external-registry-run",
                "source": "test",
                "status": "completed",
                "created_at": "2026-01-01T00:00:00+00:00",
                "parent_run_id": None,
                "output_dir": str(external_dir.resolve()),
            }
            registry = self.service._read_registry()
            registry["runs"].append(unsafe_run)
            self.service._write_registry(registry)
            self.assertNotIn("external-registry-run", {run["run_id"] for run in self.service.list_runs()})

            registry = self.service._read_registry()
            registry["runs"].append(unsafe_run)
            self.service._write_registry(registry)
            with self.assertRaises(KeyError):
                self.service.get_artifact_path("external-registry-run", "secret.txt")
            with self.assertRaisesRegex(RuntimeError, "must stay under"):
                self.service.delete_run_output("external-registry-run")
            self.assertEqual("outside-secret", secret.read_text(encoding="utf-8"))
        finally:
            for link in reversed(created_links):
                self.remove_directory_link(link)

    def test_artifact_listing_and_download_reject_direct_file_symlink(self) -> None:
        output_dir = self.repo_root / "outputs" / "symlink_artifact"
        output_dir.mkdir()
        safe_artifact = output_dir / "safe.txt"
        safe_artifact.write_text("safe", encoding="utf-8")
        secret = self.repo_root / "outside-secret.txt"
        secret.write_text("outside-secret", encoding="utf-8")
        link = output_dir / "leak.txt"
        try:
            link.symlink_to(secret)
        except OSError as exc:
            self.skipTest(f"File symlink unavailable: {exc}")

        try:
            run = next(run for run in self.service.list_runs() if run["run_id"] == "scan_symlink_artifact")
            artifact_names = {artifact["name"] for artifact in run["artifacts"]}
            self.assertIn("safe.txt", artifact_names)
            self.assertNotIn("leak.txt", artifact_names)
            self.assertEqual(safe_artifact.resolve(), self.service.get_artifact_path(run["run_id"], "safe.txt"))
            with self.assertRaises(FileNotFoundError):
                self.service.get_artifact_path(run["run_id"], "leak.txt")
        finally:
            link.unlink(missing_ok=True)

    def test_artifact_listing_ignores_visible_hidden_atomic_temp_file(self) -> None:
        output_dir = self.repo_root / "outputs" / "atomic_artifact_scan"
        output_dir.mkdir()
        visible = output_dir / "broadcast_operation_report.v1.json"
        visible.write_text("{}\n", encoding="utf-8")
        temporary = output_dir / ".broadcast_operation_report.v1.json.concurrent.tmp"
        ready = threading.Event()
        release = threading.Event()

        def hold_atomic_temp_visible() -> None:
            with temporary.open("wb") as handle:
                handle.write(b'{"partial":')
                handle.flush()
                ready.set()
                release.wait(timeout=5.0)
            temporary.unlink(missing_ok=True)

        writer = threading.Thread(target=hold_atomic_temp_visible)
        writer.start()
        self.assertTrue(ready.wait(timeout=5.0))
        try:
            artifacts = self.service._collect_artifacts(output_dir)
            names = {artifact["name"] for artifact in artifacts}
            self.assertEqual({visible.name}, names)
            self.assertNotIn(temporary, self.service._iter_artifact_paths(output_dir))
        finally:
            release.set()
            writer.join(timeout=5.0)
        self.assertFalse(writer.is_alive())

    @unittest.skipUnless(os.name == "nt", "Windows extended-length paths are platform-specific")
    def test_safe_artifact_paths_normalize_windows_extended_length_prefix(self) -> None:
        output_dir = self.repo_root / "outputs" / "extended_artifact_scan"
        output_dir.mkdir()
        artifact = output_dir / "artifact.json"
        artifact.write_text("{}\n", encoding="utf-8")
        normal_artifact = self.service._normalize_filesystem_path(artifact.resolve())
        extended_artifact = Path("\\\\?\\" + str(normal_artifact))

        resolved = self.service._resolve_safe_descendant(
            output_dir,
            extended_artifact,
            expected_kind="file",
            direct=True,
        )

        self.assertEqual(normal_artifact, resolved)
        self.assertTrue(self.service._path_is_relative_to(extended_artifact, output_dir))
        self.assertEqual([normal_artifact], self.service._iter_artifact_paths(output_dir))

    @unittest.skipUnless(os.name == "nt", "Windows ctypes cache behavior only")
    def test_ready_broadcast_identity_sampling_does_not_accumulate_ctypes_pointer_types(self) -> None:
        import ctypes

        artifact = self.write_text("outputs/ready-identity/artifact.json", "{}\n")
        self.service._windows_ready_broadcast_path_identity_token(artifact)
        pointer_types = set(ctypes._Pointer.__subclasses__())

        for _ in range(100):
            self.service._windows_ready_broadcast_path_identity_token(artifact)

        self.assertEqual(pointer_types, set(ctypes._Pointer.__subclasses__()))

    def test_list_runs_collects_metrics_artifacts_and_stats(self) -> None:
        output_dir = self.create_output_bundle("kept_baseline")
        (output_dir / "tracking_contract.v2.json").write_text(
            json.dumps(
                {
                    "schema_version": "2.0",
                    "generated_at": "2026-01-01T00:00:00+00:00",
                    "summary": {},
                    "frames": [],
                    "candidates": [],
                    "classifications": [],
                    "decisions": [],
                    "validation_errors": [],
                }
            ),
            encoding="utf-8",
        )
        write_run_artifacts(
            output_dir=output_dir,
            run={
                "run_id": "scan_kept_baseline",
                "source": "scan",
                "status": "completed",
                "created_at": "2026-01-01T00:00:00+00:00",
                "started_at": "2026-01-01T00:00:00+00:00",
                "completed_at": "2026-01-01T00:00:01+00:00",
                "config_name": "default.yaml",
                "config_path": str((self.repo_root / "config" / "default.yaml").resolve()),
                "input_video": str((self.repo_root / "data" / "input.mp4").resolve()),
                "output_dir": str(output_dir),
                "modules_enabled": {"postprocess": True, "follow_cam": True},
                "notes": None,
            },
        )

        run = self.service.list_runs()[0]

        artifact_names = {artifact["name"] for artifact in run["artifacts"]}
        self.assertIn("run_manifest.json", artifact_names)
        self.assertIn("metrics_report.json", artifact_names)
        self.assertIn("metrics_report", run["stats"])
        self.assertEqual(3, run["stats"]["raw"]["frame_count"])
        self.assertEqual({"Detected": 1, "Predicted": 1, "Lost": 1}, run["stats"]["raw"]["status_counts"])
        self.assertEqual(1, run["stats"]["cleanup"]["scrubbed_frame_count"])
        self.assertEqual("cleaned", run["stats"]["follow_cam"]["track_source"])
        self.assertIn("ball_audit.json", artifact_names)
        self.assertEqual(2, run["stats"]["ball_audit"]["tracklet_count"])
        self.assertIn("ai_review_triggers.json", artifact_names)
        self.assertIn("ai_review_triggers", run["stats"])
        self.assertTrue(run["stats"]["ai_review_triggers"]["needs_ai_review"])
        self.assertIn("event_candidates.json", artifact_names)
        self.assertIn("event_candidates", run["stats"])
        self.assertEqual("cleaned", run["stats"]["event_candidates"]["source_name"])
        self.assertIn("player_tracks.json", artifact_names)
        self.assertEqual(1, run["stats"]["player_tracks"]["track_count"])
        contract_artifact = next(
            artifact for artifact in run["artifacts"] if artifact["name"] == "tracking_contract.v2.json"
        )
        self.assertEqual("json", contract_artifact["kind"])
        self.assertEqual(
            (output_dir / "tracking_contract.v2.json").resolve(),
            self.service.get_artifact_path(run["run_id"], "tracking_contract.v2.json"),
        )

    def test_list_runs_exposes_temporal_chunk_report_and_nested_artifacts(self) -> None:
        output_dir = self.create_output_bundle("chunked_baseline")
        self.write_temporal_chunk_artifacts("chunked_baseline")
        write_run_artifacts(
            output_dir=output_dir,
            run={
                "run_id": "scan_chunked_baseline",
                "source": "scan",
                "status": "completed",
                "created_at": "2026-01-01T00:00:00+00:00",
                "started_at": "2026-01-01T00:00:00+00:00",
                "completed_at": "2026-01-01T00:00:01+00:00",
                "config_name": "default.yaml",
                "config_path": str((self.repo_root / "config" / "default.yaml").resolve()),
                "input_video": str((self.repo_root / "data" / "input.mp4").resolve()),
                "output_dir": str(output_dir),
                "modules_enabled": {"postprocess": True, "follow_cam": True, "temporal_chunks": True},
                "notes": None,
            },
        )

        run = self.service.list_runs()[0]

        artifact_by_name = {artifact["name"]: artifact for artifact in run["artifacts"]}
        self.assertEqual("json", artifact_by_name["temporal_chunks_report.json"]["kind"])
        self.assertEqual("csv", artifact_by_name["chunks/chunk_0000/ball_track.csv"]["kind"])
        self.assertEqual("jsonl", artifact_by_name["chunks/chunk_0000/debug.jsonl"]["kind"])
        self.assertEqual("json", artifact_by_name["chunks/chunk_0000/tracking_contract.v2.json"]["kind"])
        self.assertEqual("file", artifact_by_name["chunks/chunk_0000/worker.stdout.log"]["kind"])
        self.assertNotIn("chunks/chunk_0000/frames/frame_000001.jpg", artifact_by_name)
        self.assertEqual(2, run["stats"]["temporal_chunks"]["chunk_count"])
        self.assertEqual(2, run["stats"]["temporal_chunks"]["effective_workers"])
        nested_artifact = self.service.get_artifact_path(run["run_id"], "chunks/chunk_0000/debug.jsonl")
        self.assertEqual((output_dir / "chunks" / "chunk_0000" / "debug.jsonl").resolve(), nested_artifact)

    def test_download_nested_temporal_chunk_artifact_uses_relative_artifact_metadata(self) -> None:
        output_dir = self.create_output_bundle("chunked_download")
        self.write_temporal_chunk_artifacts("chunked_download")
        write_run_artifacts(
            output_dir=output_dir,
            run={
                "run_id": "scan_chunked_download",
                "source": "scan",
                "status": "completed",
                "created_at": "2026-01-01T00:00:00+00:00",
                "config_name": "default.yaml",
                "config_path": str((self.repo_root / "config" / "default.yaml").resolve()),
                "input_video": str((self.repo_root / "data" / "input.mp4").resolve()),
                "output_dir": str(output_dir),
                "modules_enabled": {"temporal_chunks": True},
            },
        )
        run = self.service.list_runs()[0]

        response = get_artifact(run["run_id"], "chunks/chunk_0000/ball_track.csv", service=self.service)
        expected_content_type = next(
            artifact["content_type"]
            for artifact in self.service.list_artifacts(run["run_id"])
            if artifact["name"] == "chunks/chunk_0000/ball_track.csv"
        )

        self.assertTrue(
            str(response.path).endswith("chunks\\chunk_0000\\ball_track.csv")
            or str(response.path).endswith("chunks/chunk_0000/ball_track.csv")
        )
        self.assertEqual(expected_content_type, response.media_type)
        self.assertEqual("ball_track.csv", response.filename)

    def test_list_runs_exposes_custom_temporal_chunk_artifact_root(self) -> None:
        output_dir = self.create_output_bundle("custom_chunk_root")
        self.write_json(
            "outputs/custom_chunk_root/temporal_chunks_report.json",
            {
                "chunk_count": 1,
                "frame_count": 2,
                "chunks_root_name": "segments",
                "chunks": [{"index": 0, "name": "chunk_0000"}],
                "execution": {"status": "succeeded", "effective_workers": 1},
                "stitch": {"status": "succeeded"},
            },
        )
        self.write_csv(
            "outputs/custom_chunk_root/segments/chunk_0000/ball_track.csv",
            [
                {"Frame": 0, "X": 10, "Y": 20, "Confidence": "0.9000", "Status": "Detected"},
                {"Frame": 1, "X": 11, "Y": 20, "Confidence": "0.9000", "Status": "Detected"},
            ],
        )
        stale_contract = {
            "schema_version": "2.0",
            "generated_at": "2026-01-01T00:00:00+00:00",
            "summary": {},
            "frames": [],
            "candidates": [],
            "classifications": [],
            "decisions": [],
            "validation_errors": [],
        }
        self.write_json(
            "outputs/custom_chunk_root/segments/chunk_0000/tracking_contract.v2.json",
            stale_contract,
        )
        self.write_json(
            "outputs/custom_chunk_root/chunks/chunk_0000/tracking_contract.v2.json",
            stale_contract,
        )
        self.write_json(
            "outputs/custom_chunk_root/older_parts/chunk_0000/tracking_contract.v2.json",
            stale_contract,
        )
        write_run_artifacts(
            output_dir=output_dir,
            run={
                "run_id": "scan_custom_chunk_root",
                "source": "scan",
                "status": "completed",
                "created_at": "2026-01-01T00:00:00+00:00",
                "config_name": "default.yaml",
                "config_path": str((self.repo_root / "config" / "default.yaml").resolve()),
                "input_video": str((self.repo_root / "data" / "input.mp4").resolve()),
                "output_dir": str(output_dir),
                "modules_enabled": {"temporal_chunks": True},
            },
        )

        run = self.service.list_runs()[0]

        artifact_names = {artifact["name"] for artifact in run["artifacts"]}
        self.assertIn("segments/chunk_0000/ball_track.csv", artifact_names)
        self.assertIn("segments/chunk_0000/tracking_contract.v2.json", artifact_names)
        self.assertNotIn("chunks/chunk_0000/tracking_contract.v2.json", artifact_names)
        self.assertNotIn("older_parts/chunk_0000/tracking_contract.v2.json", artifact_names)
        with self.assertRaises(FileNotFoundError):
            self.service.get_artifact_path(run["run_id"], "chunks/chunk_0000/tracking_contract.v2.json")
        self.assertEqual(
            (output_dir / "segments" / "chunk_0000" / "tracking_contract.v2.json").resolve(),
            self.service.get_artifact_path(run["run_id"], "segments/chunk_0000/tracking_contract.v2.json"),
        )

    def test_temporal_nested_contracts_fail_closed_without_valid_authoritative_root(self) -> None:
        for case_name, root_name, stitch_status in (
            ("missing", None, None),
            ("traversal", "../chunks", "succeeded"),
            ("failed", "chunks", "failed"),
        ):
            with self.subTest(case=case_name):
                folder_name = f"invalid_chunk_root_{case_name}"
                output_dir = self.create_output_bundle(folder_name)
                self.write_temporal_chunk_artifacts(folder_name)
                report = {
                    "chunk_count": 1,
                    "frame_count": 1,
                    "chunks": [{"index": 0, "name": "chunk_0000"}],
                    "source_chunk_names": ["chunk_0000"],
                }
                if root_name is not None:
                    report["chunks_root_name"] = root_name
                if stitch_status is not None:
                    report["stitch"] = {"status": stitch_status}
                self.write_json(f"outputs/{folder_name}/temporal_chunks_report.json", report)
                run_id = f"scan_{folder_name}"
                write_run_artifacts(
                    output_dir=output_dir,
                    run={
                        "run_id": run_id,
                        "source": "scan",
                        "status": "completed",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "config_name": "default.yaml",
                        "config_path": str((self.repo_root / "config" / "default.yaml").resolve()),
                        "input_video": str((self.repo_root / "data" / "input.mp4").resolve()),
                        "output_dir": str(output_dir),
                        "modules_enabled": {"temporal_chunks": True},
                    },
                )

                run = self.service.get_run(run_id)
                artifact_names = {artifact["name"] for artifact in run["artifacts"]}

                self.assertNotIn("chunks/chunk_0000/tracking_contract.v2.json", artifact_names)
                if case_name in {"missing", "failed"}:
                    self.assertIn("chunks/chunk_0000/ball_track.csv", artifact_names)
                else:
                    self.assertNotIn("chunks/chunk_0000/ball_track.csv", artifact_names)
                with self.assertRaises(FileNotFoundError):
                    self.service.get_artifact_path(run_id, "chunks/chunk_0000/tracking_contract.v2.json")

    def test_get_ball_audit_report_loads_json_artifact(self) -> None:
        self.create_output_bundle("kept_baseline")
        run = self.service.list_runs()[0]

        report = self.service.get_ball_audit_report(run["run_id"])

        self.assertEqual("1.0", report["schema_version"])
        self.assertEqual(2, report["summary"]["tracklet_count"])

    def test_get_ai_review_triggers_report_loads_json_artifact(self) -> None:
        self.create_output_bundle("kept_baseline")
        run = self.service.list_runs()[0]

        report = self.service.get_ai_review_triggers_report(run["run_id"])

        self.assertEqual("1.0", report["schema_version"])
        self.assertTrue(report["decision"]["needs_ai_review"])
        self.assertEqual("medium", report["decision"]["priority"])

    def test_get_player_tracks_report_loads_json_artifact(self) -> None:
        self.create_output_bundle("kept_baseline")
        run = self.service.list_runs()[0]

        report = self.service.get_player_tracks_report(run["run_id"])

        self.assertEqual("1.0", report["schema_version"])
        self.assertEqual(1, report["summary"]["track_count"])
        self.assertEqual("P001", report["tracks"][0]["id"])

    def test_get_event_candidates_report_loads_json_artifact(self) -> None:
        self.create_output_bundle("kept_baseline")
        run = self.service.list_runs()[0]

        report = self.service.get_event_candidates_report(run["run_id"])

        self.assertEqual("1.0", report["schema_version"])
        self.assertEqual("cleaned", report["source"]["name"])
        self.assertEqual(1, report["summary"]["candidate_count"])
        self.assertEqual("shot_candidate", report["candidates"][0]["type"])

    def test_list_runs_ignores_malformed_audit_artifacts(self) -> None:
        output_dir = self.create_output_bundle("kept_baseline")
        (output_dir / "ball_audit.json").write_bytes(b"\xff\xfe\xff")
        (output_dir / "ai_review_triggers.json").write_text("{", encoding="utf-8")
        (output_dir / "event_candidates.json").write_text("{", encoding="utf-8")
        (output_dir / "player_tracks.json").write_bytes(b"\xff\xfe\xff")

        runs = self.service.list_runs()

        self.assertEqual(1, len(runs))
        self.assertNotIn("ball_audit", runs[0]["stats"])
        self.assertNotIn("ai_review_triggers", runs[0]["stats"])
        self.assertNotIn("event_candidates", runs[0]["stats"])
        self.assertNotIn("player_tracks", runs[0]["stats"])

    def test_report_loaders_treat_malformed_json_as_missing(self) -> None:
        output_dir = self.create_output_bundle("kept_baseline")
        run = self.service.list_runs()[0]
        (output_dir / "ball_audit.json").write_text("{", encoding="utf-8")
        (output_dir / "ai_review_triggers.json").write_bytes(b"\xff\xfe\xff")
        (output_dir / "event_candidates.json").write_text("{", encoding="utf-8")
        (output_dir / "player_tracks.json").write_text("{", encoding="utf-8")

        with self.assertRaises(FileNotFoundError):
            self.service.get_ball_audit_report(run["run_id"])
        with self.assertRaises(FileNotFoundError):
            self.service.get_ai_review_triggers_report(run["run_id"])
        with self.assertRaises(FileNotFoundError):
            self.service.get_event_candidates_report(run["run_id"])
        with self.assertRaises(FileNotFoundError):
            self.service.get_player_tracks_report(run["run_id"])

    def test_list_runs_falls_back_when_metrics_report_is_not_an_object(self) -> None:
        output_dir = self.create_output_bundle("kept_baseline")
        (output_dir / "metrics_report.json").write_text("[]", encoding="utf-8")

        run = self.service.list_runs()[0]

        self.assertNotIn("metrics_report", run["stats"])
        self.assertEqual(3, run["stats"]["raw"]["frame_count"])
        self.assertEqual(2, run["stats"]["cleaned"]["detected"])

    def test_list_asset_groups_groups_by_input_and_keeps_unbound_legacy(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.create_output_bundle("legacy_only")

        groups = self.service.list_asset_groups()

        input_group = next(
            group for group in groups if group["input_video"] and group["input_video"]["name"] == "input.mp4"
        )
        self.assertEqual(1, input_group["run_count"])
        self.assertGreaterEqual(input_group["config_count"], 1)
        self.assertEqual(1, input_group["output_count"])
        self.assertEqual("scan_kept_baseline", input_group["runs"][0]["run_id"])
        self.assertEqual("scan_kept_baseline", input_group["outputs"][0]["run_id"])

        unbound_group = next(group for group in groups if group["is_unbound"])
        self.assertEqual("Unbound / Legacy", unbound_group["title"])
        self.assertEqual("scan_legacy_only", unbound_group["runs"][0]["run_id"])
        self.assertEqual("scan_legacy_only", unbound_group["outputs"][0]["run_id"])

    def test_create_run_uses_grouped_output_dir_layout(self) -> None:
        class PassiveThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._alive = False

            def start(self) -> None:
                self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        with mock.patch("football_tracking.api.service.threading.Thread", PassiveThread):
            created_run = self.service.create_run(
                {
                    "config_name": "default.yaml",
                    "input_video": str((self.repo_root / "data" / "input.mp4").resolve()),
                    "output_dir_name": "baseline_probe_run",
                }
            )

        self.assertEqual(
            (self.repo_root / "outputs" / "runs" / "input" / "baseline_probe_run").resolve().as_posix(),
            Path(created_run["output_dir"]).resolve().as_posix(),
        )
        self.assertTrue(Path(created_run["output_dir"]).exists())

    def test_production_trial_rejects_unsafe_patch_before_materialize_thread_or_registry(self) -> None:
        for run_id, unsafe_patch in (
            ("production_trial_model_path", {"detector": {"model_path": "weights/other.pt"}}),
            ("production_trial_unknown_tuning", {"detector": {"confidence": 0.2}}),
        ):
            with self.subTest(run_id=run_id):
                with (
                    mock.patch.object(
                        self.service,
                        "_materialize_run_config",
                        wraps=self.service._materialize_run_config,
                    ) as materialize,
                    mock.patch("football_tracking.api.service.threading.Thread") as thread,
                ):
                    with self.assertRaisesRegex(ValueError, "Unsupported production_trial config path"):
                        self.service.create_run(
                            {
                                "config_name": "default.yaml",
                                "output_dir_name": run_id,
                                "config_patch": unsafe_patch,
                                "notes": json.dumps({"purpose": "production_trial"}),
                            }
                        )
                materialize.assert_not_called()
                thread.assert_not_called()
                self.assertFalse((self.repo_root / "config" / "generated").exists())
                self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / run_id).exists())
                self.assertFalse(any(run["run_id"] == run_id for run in self.service.list_runs()))

    def test_production_trial_accepts_frontend_versioned_patch_preflight(self) -> None:
        input_video = str((self.repo_root / "data" / "input.mp4").resolve())
        created = self.create_passive_production_trial(
            run_id="production_trial_versioned",
        )

        self.assertEqual("queued", created["status"])
        self.assertEqual(
            "generated/default_field_setup_production_trial_versioned.yaml",
            created["config_name"],
        )
        generated = yaml.safe_load(Path(created["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(0.16, generated["detector"]["confidence_threshold"])
        self.assertEqual("tuning-v1", generated["metadata"]["production_tuning"]["version_id"])
        self.assertEqual(
            {
                "name": "default.yaml",
                "sha256": hashlib.sha256((self.repo_root / "config" / "default.yaml").read_bytes()).hexdigest(),
            },
            generated["metadata"]["production_workflow"]["base_config_lineage"],
        )
        self.assertEqual(input_video, generated["input_video"])
        self.assertEqual(created["output_dir"], generated["output_dir"])
        self.assertTrue(generated["postprocess"]["enabled"])
        self.assertTrue(generated["follow_cam"]["enabled"])
        self.assertEqual(0, generated["runtime"]["start_frame"])
        self.assertEqual(240, generated["runtime"]["max_frames"])
        self.assertRegex(created["config_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            hashlib.sha256(Path(created["config_path"]).read_bytes()).hexdigest(),
            created["config_sha256"],
        )

    def test_production_trial_rejects_runtime_binding_conflicts_without_side_effects(self) -> None:
        cases = (
            (
                "top_level_follow_cam",
                {"enable_follow_cam": False},
                {"purpose": "production_trial"},
                "follow_cam.enabled",
            ),
            (
                "top_level_max_frames",
                {"max_frames": 10},
                {"purpose": "production_trial"},
                "runtime.max_frames",
            ),
            (
                "machine_note_postprocess",
                {},
                {"purpose": "production_trial", "enable_postprocess": False},
                "postprocess.enabled",
            ),
        )
        for suffix, request_override, note, expected_path in cases:
            run_id = f"production_trial_conflict_{suffix}"
            with self.subTest(suffix=suffix):
                with (
                    mock.patch.object(
                        self.service,
                        "_materialize_run_config",
                        wraps=self.service._materialize_run_config,
                    ) as materialize,
                    mock.patch("football_tracking.api.service.threading.Thread") as thread,
                ):
                    with self.assertRaisesRegex(
                        ValueError,
                        rf"production_trial runtime binding conflict: {re.escape(expected_path)}",
                    ):
                        self.service.create_run(
                            {
                                "config_name": "default.yaml",
                                "input_video": str((self.repo_root / "data" / "input.mp4").resolve()),
                                "output_dir_name": run_id,
                                "config_patch": self.versioned_production_trial_patch(),
                                "enable_postprocess": True,
                                "enable_follow_cam": True,
                                "start_frame": 0,
                                "max_frames": 240,
                                "notes": json.dumps(note),
                                **request_override,
                            }
                        )
                materialize.assert_not_called()
                thread.assert_not_called()
                self.assertFalse((self.repo_root / "config" / "generated").exists())
                self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / run_id).exists())

    def test_production_trial_parent_must_exist_and_be_completed(self) -> None:
        with self.assertRaisesRegex(ValueError, "production_trial parent run does not exist"):
            self.create_passive_production_trial(
                run_id="production_trial_missing_parent_child",
                generation=2,
                parent_run_id="production_trial_missing",
            )
        self.assertFalse((self.repo_root / "config" / "generated").exists())

        parent = self.create_passive_production_trial(run_id="production_trial_pending_parent")
        with self.assertRaisesRegex(ValueError, "production_trial parent run must be terminal"):
            self.create_passive_production_trial(
                run_id="production_trial_pending_child",
                generation=2,
                parent_run_id=str(parent["run_id"]),
            )
        self.assertFalse(
            (
                self.repo_root / "config" / "generated" / "default_field_setup_production_trial_pending_child.yaml"
            ).exists()
        )

    def test_production_trial_first_run_accepts_self_consistent_local_draft_history(self) -> None:
        patch = self.versioned_production_trial_patch()
        prior = patch["metadata"]["production_tuning"]  # type: ignore[index]
        current = json.loads(json.dumps(prior))
        current["version_id"] = "tuning-local-v2"
        current["parent_version_id"] = prior["version_id"]
        current["created_at"] = "2026-07-17T12:02:00.000Z"
        current["history"] = [
            {
                "version_id": prior["version_id"],
                "created_at": prior["created_at"],
                "values_sha256": prior["values_sha256"],
                "values": prior["values"],
            }
        ]
        patch["metadata"]["production_tuning"] = current  # type: ignore[index]

        created = self.create_passive_production_trial(
            run_id="production_trial_local_history_first_run",
            patch=patch,
        )

        self.assertIsNone(created["parent_run_id"])
        persisted = yaml.safe_load(Path(created["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual("tuning-local-v2", persisted["metadata"]["production_tuning"]["version_id"])

    def test_production_trial_root_requires_complete_note_and_source_contract(self) -> None:
        with self.assertRaisesRegex(ValueError, "production_trial note contract is incomplete"):
            self.service.create_run(
                {
                    "config_name": "default.yaml",
                    "output_dir_name": "production_trial_incomplete_note",
                    "config_patch": self.versioned_production_trial_patch(),
                    "notes": json.dumps({"purpose": "production_trial"}),
                }
            )

        request = self.production_trial_request(run_id="production_trial_missing_source_contract")
        workflow = request["config_patch"]["metadata"]["production_workflow"]  # type: ignore[index]
        del workflow["source_signature"]
        with self.assertRaisesRegex(ValueError, "production_trial source identity is unavailable"):
            self.service.create_run(request)

    def test_production_trial_parent_must_match_workflow_and_source(self) -> None:
        parent = self.create_passive_production_trial(run_id="production_trial_lineage_parent")
        self.mark_run_completed(str(parent["run_id"]))

        with self.assertRaisesRegex(ValueError, "production_trial parent workflow does not match"):
            self.create_passive_production_trial(
                run_id="production_trial_foreign_workflow_child",
                workflow_id="workflow-b",
                generation=2,
                parent_run_id=str(parent["run_id"]),
            )

        different_input = str((self.repo_root / "data" / "clip.mov").resolve())
        source_patch = self.versioned_production_trial_patch()
        source_patch["input_video"] = different_input
        with self.assertRaisesRegex(ValueError, "production_trial parent source does not match"):
            self.create_passive_production_trial(
                run_id="production_trial_foreign_source_child",
                patch=source_patch,
                generation=2,
                parent_run_id=str(parent["run_id"]),
                input_video=different_input,
            )

    def test_production_trial_parent_config_digest_blocks_tampered_lineage(self) -> None:
        parent = self.create_passive_production_trial(run_id="production_trial_tamper_parent")
        parent = self.complete_production_trial_via_execute_run(parent)
        parent_config = Path(str(parent["config_path"]))
        parent_config.write_text(parent_config.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "production_trial parent config digest does not match"):
            self.create_passive_production_trial(
                run_id="production_trial_tamper_child",
                generation=2,
                parent_run_id=str(parent["run_id"]),
            )

    def test_production_trial_completed_lifecycle_preserves_config_digest_for_child_lineage(self) -> None:
        parent = self.create_passive_production_trial(run_id="production_trial_completed_parent")
        expected_digest = parent["config_sha256"]

        completed_parent = self.complete_production_trial_via_execute_run(parent)

        self.assertEqual("completed", completed_parent["status"])
        self.assertEqual(expected_digest, completed_parent["config_sha256"])
        manifest = json.loads(
            (Path(str(completed_parent["output_dir"])) / "run_manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(expected_digest, manifest["config_sha256"])
        child = self.create_passive_production_trial(
            run_id="production_trial_completed_child",
            generation=2,
            parent_run_id=str(completed_parent["run_id"]),
        )
        self.assertEqual(completed_parent["run_id"], child["parent_run_id"])

    def test_production_trial_execution_fails_if_persisted_config_drifts(self) -> None:
        parent = self.create_passive_production_trial(run_id="production_trial_drift_parent")
        expected_digest = parent["config_sha256"]
        parent_config = Path(str(parent["config_path"]))
        parent_config.write_text(parent_config.read_text(encoding="utf-8") + "\n# drifted\n", encoding="utf-8")

        failed_parent = self.complete_production_trial_via_execute_run(parent)

        self.assertEqual("failed", failed_parent["status"])
        self.assertEqual(expected_digest, failed_parent["config_sha256"])
        self.assertIn("config digest changed during execution", failed_parent["error"])

    def test_production_trial_base_snapshot_rewrite_before_materialize_fails_closed(self) -> None:
        run_id = "production_trial_base_snapshot_rewrite"
        base_config_path = self.repo_root / "config" / "default.yaml"
        original_materialize = self.service._materialize_run_config

        def rewrite_base_before_materialize(**kwargs):
            base_config_path.write_bytes(base_config_path.read_bytes() + b"\n# rewritten\n")
            return original_materialize(**kwargs)

        with (
            mock.patch.object(
                self.service,
                "_materialize_run_config",
                side_effect=rewrite_base_before_materialize,
            ),
            self.assertRaisesRegex(
                ValueError,
                "production_trial base config changed during creation",
            ),
        ):
            self.create_passive_production_trial(run_id=run_id)

        self.assert_failed_trial_creation_left_no_side_effects(run_id)

    def test_production_trial_parent_snapshot_rewrite_between_hash_and_parse_fails_closed(
        self,
    ) -> None:
        parent = self.create_passive_production_trial(
            run_id="production_trial_parent_snapshot_parent",
            workflow_id="workflow-parent-snapshot",
        )
        self.mark_run_completed(str(parent["run_id"]))
        parent_config_path = Path(str(parent["config_path"]))
        original_parse = self.service._parse_yaml_config_bytes
        rewritten = False

        def rewrite_parent_before_parse(content: bytes, config_path: Path):
            nonlocal rewritten
            if config_path == parent_config_path and not rewritten:
                rewritten = True
                parent_config_path.write_bytes(content + b"\n# rewritten\n")
            return original_parse(content, config_path)

        run_id = "production_trial_parent_snapshot_child"
        with (
            mock.patch.object(
                self.service,
                "_parse_yaml_config_bytes",
                side_effect=rewrite_parent_before_parse,
            ),
            self.assertRaisesRegex(
                ValueError,
                "production_trial parent config digest does not match",
            ),
        ):
            self.create_passive_production_trial(
                run_id=run_id,
                workflow_id="workflow-parent-snapshot",
                generation=2,
                parent_run_id=str(parent["run_id"]),
            )

        self.assertTrue(rewritten)
        self.assert_failed_trial_creation_left_no_side_effects(run_id)

    def test_production_trial_materialized_snapshot_post_publish_drift_fails_closed(self) -> None:
        run_id = "production_trial_materialized_snapshot_drift"
        original_verify = self.service._verify_materialized_config_snapshot
        drifted = False

        def drift_after_first_verification(snapshot: Any) -> None:
            nonlocal drifted
            original_verify(snapshot)
            if not drifted:
                drifted = True
                snapshot.path.write_bytes(snapshot.content + b"\n# drifted\n")

        with (
            mock.patch.object(
                self.service,
                "_verify_materialized_config_snapshot",
                side_effect=drift_after_first_verification,
            ),
            self.assertRaisesRegex(
                ValueError,
                "production_trial materialized config snapshot changed",
            ),
        ):
            self.create_passive_production_trial(run_id=run_id)

        self.assertTrue(drifted)
        self.assert_failed_trial_creation_left_no_side_effects(run_id)

    def test_production_trial_child_cannot_mutate_parent_calibration_geometry(self) -> None:
        mutations = {
            "filtering.roi": lambda patch: patch["filtering"].__setitem__("roi", [11, 20, 600, 340]),
            "scene_bias.enabled": lambda patch: patch["scene_bias"].__setitem__("enabled", False),
            "scene_bias.ground_zones": lambda patch: patch["scene_bias"].__setitem__(
                "ground_zones",
                [
                    {
                        "name": "production_field",
                        "points": [[11, 20], [600, 20], [600, 340], [11, 340]],
                    }
                ],
            ),
            "scene_bias.negative_rois": lambda patch: patch["scene_bias"].__setitem__(
                "negative_rois",
                [
                    {
                        "name": "scoreboard",
                        "points": [[10, 20], [40, 20], [40, 50], [10, 50]],
                    }
                ],
            ),
        }
        for index, (path, mutate) in enumerate(mutations.items(), start=1):
            with self.subTest(path=path):
                parent = self.create_passive_production_trial(
                    run_id=f"production_trial_geometry_parent_{index}",
                    workflow_id=f"workflow-geometry-{index}",
                )
                self.mark_run_completed(str(parent["run_id"]))
                child_patch = self.versioned_production_trial_patch()
                mutate(child_patch)
                with self.assertRaisesRegex(
                    ValueError,
                    rf"production_trial parent calibration geometry does not match: {re.escape(path)}",
                ):
                    self.create_passive_production_trial(
                        run_id=f"production_trial_geometry_child_{index}",
                        patch=child_patch,
                        workflow_id=f"workflow-geometry-{index}",
                        generation=2,
                        parent_run_id=str(parent["run_id"]),
                    )

    def test_production_trial_new_root_can_use_new_calibration_geometry(self) -> None:
        previous_root = self.create_passive_production_trial(
            run_id="production_trial_previous_calibration_root",
            workflow_id="workflow-previous-calibration",
        )
        self.mark_run_completed(str(previous_root["run_id"]))
        patch = self.versioned_production_trial_patch()
        patch["filtering"]["roi"] = [11, 21, 601, 341]  # type: ignore[index]
        patch["scene_bias"]["ground_zones"] = [  # type: ignore[index]
            {
                "name": "new_calibration_field",
                "points": [[11, 21], [601, 21], [601, 341], [11, 341]],
            }
        ]
        patch["scene_bias"]["negative_rois"] = [  # type: ignore[index]
            {
                "name": "new_calibration_exclusion",
                "points": [[20, 30], [50, 30], [50, 60], [20, 60]],
            }
        ]

        root = self.create_passive_production_trial(
            run_id="production_trial_new_calibration_root",
            patch=patch,
            workflow_id="workflow-new-calibration",
            note_overrides={"calibration_digest": "3" * 64},
        )

        persisted = yaml.safe_load(Path(str(root["config_path"])).read_text(encoding="utf-8"))
        self.assertEqual([11, 21, 601, 341], persisted["filtering"]["roi"])
        self.assertEqual("new_calibration_field", persisted["scene_bias"]["ground_zones"][0]["name"])
        self.assertEqual(
            "new_calibration_exclusion",
            persisted["scene_bias"]["negative_rois"][0]["name"],
        )

    def test_production_trial_failed_parent_can_continue_linear_rerun(self) -> None:
        parent = self.create_passive_production_trial(
            run_id="production_trial_failed_parent",
            workflow_id="workflow-failed-rerun",
        )
        registry = self.service._read_registry()
        parent_record = next(item for item in registry["runs"] if item["run_id"] == parent["run_id"])
        parent_record["status"] = "failed"
        parent_record["started_at"] = "2026-07-17T12:00:00+00:00"
        parent_record["completed_at"] = "2026-07-17T12:01:00+00:00"
        parent_record["error"] = "decoder failed"
        self.service._write_registry(registry)

        child = self.create_passive_production_trial(
            run_id="production_trial_failed_child",
            workflow_id="workflow-failed-rerun",
            generation=2,
            parent_run_id=str(parent["run_id"]),
        )

        self.assertEqual(parent["run_id"], child["parent_run_id"])

    def test_production_trial_existing_modern_workflow_rejects_dropped_parent(self) -> None:
        with self.assertRaisesRegex(ValueError, "production_trial root generation must be 1"):
            self.create_passive_production_trial(
                run_id="production_trial_disguised_later_root",
                workflow_id="workflow-disguised-root",
                generation=2,
            )
        parent = self.create_passive_production_trial(
            run_id="production_trial_modern_root",
            workflow_id="workflow-modern-root",
        )
        self.mark_run_completed(str(parent["run_id"]))

        with self.assertRaisesRegex(
            ValueError,
            "production_trial existing workflow requires parent_run_id",
        ):
            self.create_passive_production_trial(
                run_id="production_trial_duplicate_modern_root",
                workflow_id="workflow-modern-root",
            )

    def test_production_trial_legacy_restart_is_explicit_unique_and_workflow_bound(self) -> None:
        legacy = self.create_passive_production_trial(
            run_id="production_trial_legacy_all_lost",
            workflow_id="workflow-legacy-restart",
        )
        registry = self.service._read_registry()
        legacy_record = next(item for item in registry["runs"] if item["run_id"] == legacy["run_id"])
        legacy_record["status"] = "completed"
        legacy_record["started_at"] = "2026-07-17T12:00:00+00:00"
        legacy_record["completed_at"] = "2026-07-17T12:01:00+00:00"
        legacy_record.pop("config_sha256")
        self.service._write_registry(registry)

        with self.assertRaisesRegex(ValueError, "production_trial legacy restart must be explicit"):
            self.create_passive_production_trial(
                run_id="production_trial_silent_legacy_root",
                workflow_id="workflow-legacy-restart",
            )
        with self.assertRaisesRegex(ValueError, "production_trial legacy restart workflow does not match"):
            self.create_passive_production_trial(
                run_id="production_trial_forged_legacy_root",
                workflow_id="workflow-forged-legacy-restart",
                note_overrides={"legacy_restart_run_id": legacy["run_id"]},
            )
        with self.assertRaisesRegex(
            ValueError,
            "production_trial legacy restart base config lineage does not match",
        ):
            self.create_passive_production_trial(
                run_id="production_trial_legacy_base_switch",
                workflow_id="workflow-legacy-restart",
                note_overrides={"legacy_restart_run_id": legacy["run_id"]},
                config_name="alt.yaml",
            )

        restarted = self.create_passive_production_trial(
            run_id="production_trial_explicit_legacy_root",
            workflow_id="workflow-legacy-restart",
            generation=1,
            note_overrides={"legacy_restart_run_id": legacy["run_id"]},
        )
        self.assertIsNone(restarted["parent_run_id"])
        self.assertRegex(str(restarted["config_sha256"]), r"^[0-9a-f]{64}$")

        with self.assertRaisesRegex(
            ValueError,
            "production_trial existing workflow requires parent_run_id",
        ):
            self.create_passive_production_trial(
                run_id="production_trial_duplicate_legacy_restart",
                workflow_id="workflow-legacy-restart",
                generation=1,
                note_overrides={"legacy_restart_run_id": legacy["run_id"]},
            )

    def test_production_trial_legacy_restart_requires_chain_tip_and_allows_unique_tip(self) -> None:
        workflow_id = "workflow-legacy-chain-tip"
        parent = self.create_passive_production_trial(
            run_id="production_trial_legacy_chain_parent",
            workflow_id=workflow_id,
        )
        self.mark_run_completed(str(parent["run_id"]))
        child = self.create_passive_production_trial(
            run_id="production_trial_legacy_chain_tip",
            workflow_id=workflow_id,
            generation=2,
            parent_run_id=str(parent["run_id"]),
        )
        self.mark_run_completed(str(child["run_id"]))
        registry = self.service._read_registry()
        for record in registry["runs"]:
            if record.get("run_id") in {parent["run_id"], child["run_id"]}:
                record.pop("config_sha256", None)
        self.service._write_registry(registry)

        rejected_run_id = "production_trial_legacy_non_tip_restart"
        with self.assertRaisesRegex(
            ValueError,
            "production_trial legacy restart target is not the unique authoritative terminal tip",
        ):
            self.create_passive_production_trial(
                run_id=rejected_run_id,
                workflow_id=workflow_id,
                note_overrides={"legacy_restart_run_id": parent["run_id"]},
            )
        self.assert_failed_trial_creation_left_no_side_effects(rejected_run_id)

        restarted = self.create_passive_production_trial(
            run_id="production_trial_legacy_unique_tip_restart",
            workflow_id=workflow_id,
            note_overrides={"legacy_restart_run_id": child["run_id"]},
        )
        self.assertIsNone(restarted["parent_run_id"])
        self.assertRegex(str(restarted["config_sha256"]), r"^[0-9a-f]{64}$")

    def test_production_trial_legacy_restart_rejects_multiple_terminal_leaves(self) -> None:
        workflow_id = "workflow-legacy-multiple-leaves"
        legacy = self.create_passive_production_trial(
            run_id="production_trial_legacy_leaf_a",
            workflow_id=workflow_id,
        )
        self.mark_run_completed(str(legacy["run_id"]))
        registry = self.service._read_registry()
        first = next(item for item in registry["runs"] if item["run_id"] == legacy["run_id"])
        first.pop("config_sha256", None)
        second = deepcopy(first)
        second["run_id"] = "production_trial_legacy_leaf_b"
        second["parent_run_id"] = None
        second_note = json.loads(str(second["notes"]))
        second_note["output_id"] = "legacy_leaf_b"
        second_note["submission_id"] = "submission-legacy_leaf_b"
        second["notes"] = json.dumps(second_note)
        registry["runs"].append(second)
        self.service._write_registry(registry)

        run_id = "production_trial_legacy_multiple_leaves_restart"
        with self.assertRaisesRegex(
            ValueError,
            "production_trial legacy restart target is not the unique authoritative terminal tip",
        ):
            self.create_passive_production_trial(
                run_id=run_id,
                workflow_id=workflow_id,
                note_overrides={"legacy_restart_run_id": legacy["run_id"]},
            )
        self.assert_failed_trial_creation_left_no_side_effects(run_id)

    def test_production_trial_legacy_restart_rejects_ambiguous_parent_topology(self) -> None:
        workflow_id = "workflow-legacy-ambiguous-topology"
        legacy = self.create_passive_production_trial(
            run_id="production_trial_legacy_ambiguous_root",
            workflow_id=workflow_id,
        )
        self.mark_run_completed(str(legacy["run_id"]))
        registry = self.service._read_registry()
        root = next(item for item in registry["runs"] if item["run_id"] == legacy["run_id"])
        root.pop("config_sha256", None)
        ambiguous = deepcopy(root)
        ambiguous["run_id"] = "production_trial_legacy_orphan"
        ambiguous["parent_run_id"] = "production_trial_missing_parent"
        ambiguous_note = json.loads(str(ambiguous["notes"]))
        ambiguous_note["generation"] = 2
        ambiguous_note["output_id"] = "legacy_orphan"
        ambiguous_note["submission_id"] = "submission-legacy_orphan"
        ambiguous["notes"] = json.dumps(ambiguous_note)
        registry["runs"].append(ambiguous)
        self.service._write_registry(registry)

        run_id = "production_trial_legacy_ambiguous_restart"
        with self.assertRaisesRegex(
            ValueError,
            "production_trial legacy restart target is not the unique authoritative terminal tip",
        ):
            self.create_passive_production_trial(
                run_id=run_id,
                workflow_id=workflow_id,
                note_overrides={"legacy_restart_run_id": legacy["run_id"]},
            )
        self.assert_failed_trial_creation_left_no_side_effects(run_id)

    def test_production_trial_child_cannot_switch_immutable_base_config_lineage(self) -> None:
        parent = self.create_passive_production_trial(
            run_id="production_trial_base_parent",
            workflow_id="workflow-base-lineage",
        )
        self.mark_run_completed(str(parent["run_id"]))
        self.write_text("weights/other.pt", "different model")
        model_config = build_sample_config("./outputs/model_alt")
        model_config["detector"] = {"model_path": "./weights/other.pt"}
        self.write_yaml("config/model_alt.yaml", model_config)

        for index, config_name in enumerate(("alt.yaml", "model_alt.yaml"), start=1):
            with self.subTest(config_name=config_name):
                with self.assertRaisesRegex(
                    ValueError,
                    "production_trial parent base config lineage does not match",
                ):
                    self.create_passive_production_trial(
                        run_id=f"production_trial_base_child_{index}",
                        workflow_id="workflow-base-lineage",
                        generation=2,
                        parent_run_id=str(parent["run_id"]),
                        config_name=config_name,
                    )

        default_config = self.repo_root / "config" / "default.yaml"
        default_config.write_text(
            default_config.read_text(encoding="utf-8") + "\n# modified in place\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(
            ValueError,
            "production_trial parent base config lineage does not match",
        ):
            self.create_passive_production_trial(
                run_id="production_trial_base_child_modified_in_place",
                workflow_id="workflow-base-lineage",
                generation=2,
                parent_run_id=str(parent["run_id"]),
            )

    def test_production_trial_rejects_stale_source_signature_before_materialization(self) -> None:
        patch = self.versioned_production_trial_patch()
        patch["metadata"]["production_workflow"] = {  # type: ignore[index]
            "purpose": "production_trial",
            "source_signature": {
                "path": str((self.repo_root / "data" / "input.mp4").resolve()),
                "size_bytes": 999,
                "modified_at": "2026-07-17T12:00:00+00:00",
            },
        }
        with mock.patch.object(
            self.service,
            "_materialize_run_config",
            wraps=self.service._materialize_run_config,
        ) as materialize:
            with self.assertRaisesRegex(ValueError, "production_trial source signature is stale or invalid"):
                self.service.create_run(
                    {
                        "config_name": "default.yaml",
                        "input_video": str((self.repo_root / "data" / "input.mp4").resolve()),
                        "output_dir_name": "production_trial_stale_source",
                        "config_patch": patch,
                        "enable_postprocess": True,
                        "enable_follow_cam": True,
                        "start_frame": 0,
                        "max_frames": 240,
                        "notes": json.dumps({"purpose": "production_trial"}),
                    }
                )
        materialize.assert_not_called()

    def test_production_trial_rejects_hybrid_mode_before_materialization(self) -> None:
        with mock.patch.object(
            self.service,
            "_materialize_run_config",
            wraps=self.service._materialize_run_config,
        ) as materialize:
            with self.assertRaisesRegex(ValueError, "production_trial requires pipeline_mode=standard"):
                self.service.create_run(
                    {
                        "config_name": "default.yaml",
                        "output_dir_name": "production_trial_hybrid",
                        "pipeline_mode": "broadcast_hybrid",
                        "config_patch": self.versioned_production_trial_patch(),
                        "notes": json.dumps({"purpose": "production_trial"}),
                    }
                )
        materialize.assert_not_called()

    def test_production_trial_parent_accepts_identical_tuning_envelope(self) -> None:
        parent = self.create_passive_production_trial(run_id="production_trial_identical_parent")
        self.mark_run_completed(str(parent["run_id"]))

        child = self.create_passive_production_trial(
            run_id="production_trial_identical_child",
            generation=2,
            parent_run_id=str(parent["run_id"]),
        )

        self.assertEqual(parent["run_id"], child["parent_run_id"])

    def test_production_trial_parent_rejects_replay_calibration_change_and_fork(self) -> None:
        parent = self.create_passive_production_trial(run_id="production_trial_linear_parent")
        self.mark_run_completed(str(parent["run_id"]))

        with self.assertRaisesRegex(ValueError, "production_trial parent generation does not match"):
            self.create_passive_production_trial(
                run_id="production_trial_replayed_generation",
                generation=1,
                parent_run_id=str(parent["run_id"]),
            )
        with self.assertRaisesRegex(ValueError, "production_trial parent calibration does not match"):
            self.create_passive_production_trial(
                run_id="production_trial_changed_calibration",
                generation=2,
                parent_run_id=str(parent["run_id"]),
                note_overrides={"calibration_digest": "3" * 64},
            )

        child = self.create_passive_production_trial(
            run_id="production_trial_linear_child",
            generation=2,
            parent_run_id=str(parent["run_id"]),
        )
        self.mark_run_completed(str(child["run_id"]))
        with self.assertRaisesRegex(ValueError, "production_trial parent run already has a child"):
            self.create_passive_production_trial(
                run_id="production_trial_forked_sibling",
                generation=2,
                parent_run_id=str(parent["run_id"]),
            )

    def test_production_trial_parent_accepts_only_strictly_appended_tuning_history(self) -> None:
        parent_patch = self.versioned_production_trial_patch()
        parent = self.create_passive_production_trial(
            run_id="production_trial_append_parent",
            patch=parent_patch,
        )
        self.mark_run_completed(str(parent["run_id"]))

        child_patch = json.loads(json.dumps(parent_patch))
        parent_tuning = parent_patch["metadata"]["production_tuning"]  # type: ignore[index]
        child_tuning = child_patch["metadata"]["production_tuning"]
        child_values = child_tuning["values"]
        child_values["detector.confidence_threshold"] = 0.17
        child_tuning["version_id"] = "tuning-v2"
        child_tuning["parent_version_id"] = parent_tuning["version_id"]
        child_tuning["created_at"] = "2026-07-17T12:02:00.000Z"
        child_tuning["values_sha256"] = production_tuning_values_sha256(child_values)
        child_tuning["history"] = [
            {
                "version_id": parent_tuning["version_id"],
                "created_at": parent_tuning["created_at"],
                "values_sha256": parent_tuning["values_sha256"],
                "values": parent_tuning["values"],
            }
        ]
        child_patch["detector"]["confidence_threshold"] = 0.17

        child = self.create_passive_production_trial(
            run_id="production_trial_append_child",
            patch=child_patch,
            generation=2,
            parent_run_id=str(parent["run_id"]),
        )
        self.assertEqual(parent["run_id"], child["parent_run_id"])

        self.mark_run_completed(str(child["run_id"]))
        forged_patch = json.loads(json.dumps(child_patch))
        forged_tuning = forged_patch["metadata"]["production_tuning"]
        forged_tuning["version_id"] = "tuning-v3"
        forged_tuning["parent_version_id"] = "forged-v2"
        forged_tuning["history"][-1]["version_id"] = "forged-v2"
        with self.assertRaisesRegex(ValueError, "production_trial tuning history must append parent"):
            self.create_passive_production_trial(
                run_id="production_trial_forged_child",
                patch=forged_patch,
                generation=3,
                parent_run_id=str(child["run_id"]),
            )

    def test_production_trial_parent_accepts_multiple_local_tuning_drafts_as_strict_prefix(self) -> None:
        parent_patch = self.versioned_production_trial_patch()
        parent = self.create_passive_production_trial(
            run_id="production_trial_multi_draft_parent",
            patch=parent_patch,
            workflow_id="workflow-multi-draft",
        )
        self.mark_run_completed(str(parent["run_id"]))
        parent_tuning = parent_patch["metadata"]["production_tuning"]  # type: ignore[index]
        parent_snapshot = {
            "version_id": parent_tuning["version_id"],
            "created_at": parent_tuning["created_at"],
            "values_sha256": parent_tuning["values_sha256"],
            "values": parent_tuning["values"],
        }
        v2_values = json.loads(json.dumps(parent_tuning["values"]))
        v2_values["detector.confidence_threshold"] = 0.17
        v2 = {
            "schema_version": "1.0",
            "version_id": "tuning-local-v2",
            "parent_version_id": parent_tuning["version_id"],
            "created_at": "2026-07-17T12:02:00.000Z",
            "values_sha256": production_tuning_values_sha256(v2_values),
            "values": v2_values,
            "history": [parent_snapshot],
        }
        v2_snapshot = {
            "version_id": v2["version_id"],
            "created_at": v2["created_at"],
            "values_sha256": v2["values_sha256"],
            "values": v2["values"],
        }
        v3_values = json.loads(json.dumps(v2_values))
        v3_values["detector.confidence_threshold"] = 0.18
        valid_patch = json.loads(json.dumps(parent_patch))
        valid_patch["detector"]["confidence_threshold"] = 0.18
        valid_patch["metadata"]["production_tuning"] = {
            "schema_version": "1.0",
            "version_id": "tuning-local-v3",
            "parent_version_id": v2["version_id"],
            "created_at": "2026-07-17T12:03:00.000Z",
            "values_sha256": production_tuning_values_sha256(v3_values),
            "values": v3_values,
            "history": [parent_snapshot, v2_snapshot],
        }

        omitted_parent = json.loads(json.dumps(valid_patch))
        omitted_parent["metadata"]["production_tuning"]["history"] = [v2_snapshot]
        with self.assertRaisesRegex(ValueError, "production_trial tuning history must append parent"):
            self.create_passive_production_trial(
                run_id="production_trial_multi_draft_omitted_parent",
                patch=omitted_parent,
                workflow_id="workflow-multi-draft",
                generation=2,
                parent_run_id=str(parent["run_id"]),
            )

        rewritten_parent = json.loads(json.dumps(valid_patch))
        rewritten_parent["metadata"]["production_tuning"]["history"][0]["created_at"] = "2026-07-17T11:59:00.000Z"
        with self.assertRaisesRegex(ValueError, "production_trial tuning history must append parent"):
            self.create_passive_production_trial(
                run_id="production_trial_multi_draft_rewritten_parent",
                patch=rewritten_parent,
                workflow_id="workflow-multi-draft",
                generation=2,
                parent_run_id=str(parent["run_id"]),
            )

        tampered_local = json.loads(json.dumps(valid_patch))
        tampered_local["metadata"]["production_tuning"]["history"][1]["values"]["detector.confidence_threshold"] = 0.19
        with self.assertRaisesRegex(ValueError, "values_sha256 does not match values"):
            self.create_passive_production_trial(
                run_id="production_trial_multi_draft_tampered_local",
                patch=tampered_local,
                workflow_id="workflow-multi-draft",
                generation=2,
                parent_run_id=str(parent["run_id"]),
            )

        child = self.create_passive_production_trial(
            run_id="production_trial_multi_draft_child",
            patch=valid_patch,
            workflow_id="workflow-multi-draft",
            generation=2,
            parent_run_id=str(parent["run_id"]),
        )
        self.assertEqual(parent["run_id"], child["parent_run_id"])

    def test_production_trial_normalizes_bounded_legacy_tuning_before_persistence(self) -> None:
        patch = self.versioned_production_trial_patch()
        del patch["metadata"]["production_tuning"]  # type: ignore[index]
        created = self.create_passive_production_trial(
            run_id="production_trial_legacy_tuning",
            patch=patch,
            workflow_id="workflow-legacy-tuning",
        )

        generated = yaml.safe_load(Path(created["config_path"]).read_text(encoding="utf-8"))
        tuning = generated["metadata"]["production_tuning"]
        self.assertEqual(0.16, tuning["values"]["detector.confidence_threshold"])
        self.assertEqual(
            production_tuning_values_sha256(tuning["values"]),
            tuning["values_sha256"],
        )
        self.assertTrue(tuning["version_id"].startswith("legacy-"))
        self.assertIsNone(tuning["parent_version_id"])
        self.assertEqual([], tuning["history"])

    def test_production_trial_output_collision_precedes_config_materialization(self) -> None:
        run_id = "production_trial_output_collision"
        output_dir = self.repo_root / "outputs" / "runs" / "input" / run_id
        output_dir.mkdir(parents=True)
        (output_dir / "existing.txt").write_text("keep", encoding="utf-8")

        with mock.patch.object(
            self.service,
            "_materialize_run_config",
            wraps=self.service._materialize_run_config,
        ) as materialize:
            with self.assertRaises(FileExistsError):
                self.service.create_run(
                    {
                        "config_name": "default.yaml",
                        "output_dir_name": run_id,
                        "config_patch": self.versioned_production_trial_patch(),
                        "notes": json.dumps({"purpose": "production_trial"}),
                    }
                )

        materialize.assert_not_called()
        self.assertEqual("keep", (output_dir / "existing.txt").read_text(encoding="utf-8"))

    def test_production_trial_active_run_collision_has_no_persistent_side_effects(self) -> None:
        active_output = self.repo_root / "outputs" / "runs" / "input" / "active_run"
        self.service._write_registry(
            {
                "runs": [
                    {
                        "run_id": "active_run",
                        "source": "api",
                        "status": "running",
                        "created_at": "2026-07-17T12:00:00+00:00",
                        "output_dir": str(active_output),
                        "modules_enabled": {},
                    }
                ]
            }
        )
        run_id = "production_trial_blocked_active"
        generated = self.repo_root / "config" / "generated" / f"default_field_setup_{run_id}.yaml"
        output_dir = self.repo_root / "outputs" / "runs" / "input" / run_id

        with mock.patch("football_tracking.api.service.threading.Thread") as thread:
            with self.assertRaisesRegex(RuntimeError, "Another run is already active: active_run"):
                self.service.create_run(self.production_trial_request(run_id=run_id))

        thread.assert_not_called()
        self.assertFalse(generated.exists())
        self.assertFalse(output_dir.exists())
        self.assertEqual(["active_run"], [run["run_id"] for run in self.service.list_runs()])
        self.assertNotIn(run_id, self.service._active_threads)
        self.assertNotIn(run_id, self.service._cancel_events)

    def test_production_trial_generated_config_collision_is_never_overwritten(self) -> None:
        run_id = "production_trial_config_collision"
        generated = self.repo_root / "config" / "generated" / f"default_field_setup_{run_id}.yaml"
        generated.parent.mkdir(parents=True)
        generated.write_text("sentinel: keep\n", encoding="utf-8")

        with mock.patch("football_tracking.api.service.threading.Thread") as thread:
            with self.assertRaises(FileExistsError):
                self.service.create_run(self.production_trial_request(run_id=run_id))

        thread.assert_not_called()
        self.assertEqual("sentinel: keep\n", generated.read_text(encoding="utf-8"))

    def test_create_run_thread_start_failure_cleans_reservation_registry_and_output(self) -> None:
        class FailingStartThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                pass

            def start(self) -> None:
                raise RuntimeError("thread start failed")

            def is_alive(self) -> bool:
                return False

        with mock.patch("football_tracking.api.service.threading.Thread", FailingStartThread):
            with self.assertRaisesRegex(RuntimeError, "thread start failed"):
                self.service.create_run(
                    {
                        "config_name": "default.yaml",
                        "input_video": str((self.repo_root / "data" / "input.mp4").resolve()),
                        "output_dir_name": "baseline_start_failed",
                    }
                )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "baseline_start_failed").exists())
        self.assertEqual([], [run for run in self.service.list_runs() if run["run_id"] == "baseline_start_failed"])
        self.assertNotIn("baseline_start_failed", self.service._active_threads)
        self.assertNotIn("baseline_start_failed", self.service._cancel_events)

    def test_normal_create_run_still_requires_config_name(self) -> None:
        with self.assertRaises(ValidationError):
            CreateRunRequest(output_dir_name="missing_config")

        with self.assertRaisesRegex(ValueError, "config_name"):
            self.service.create_run({"output_dir_name": "missing_config"})

    def test_create_run_request_strips_approved_child_fields(self) -> None:
        request = CreateRunRequest(
            parent_run_id=" parent_run ",
            approved_action_ids=[" approval_001 ", " ", ""],
            approved_actions_artifact_name=" approvals.json ",
        )

        self.assertEqual("parent_run", request.parent_run_id)
        self.assertEqual(["approval_001"], request.approved_action_ids)
        self.assertEqual("approvals.json", request.approved_actions_artifact_name)

        with self.assertRaises(ValidationError):
            CreateRunRequest(parent_run_id=" ", approved_actions_artifact_name=" ")

    def test_approved_child_run_executes_selected_id_without_mutating_parent(self) -> None:
        parent_output_dir = self.create_output_bundle("kept_baseline")
        self.write_json(
            "outputs/kept_baseline/metrics_report.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-06-22T00:00:00+00:00",
                "tracks": {
                    "raw": {"frame_count": 3000},
                    "cleaned": {"frame_count": 3000},
                },
            },
        )
        self.write_json(
            "outputs/kept_baseline/review_packets.json",
            {
                "packets": [
                    {
                        "packet_id": "packet_2079",
                        "source": {"kind": "test", "start_frame": 4, "end_frame": 6},
                        "window": {"start_frame": 4, "end_frame": 6},
                    },
                    {
                        "packet_id": "packet_skip",
                        "source": {"kind": "test", "start_frame": 20, "end_frame": 30},
                        "window": {"start_frame": 20, "end_frame": 30},
                    },
                ]
            },
        )
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "source_report": "ai_improvement_report.json",
                "metadata": {"kept": True},
                "approved_actions": [
                    {
                        "approval_id": "approval_keep",
                        "improvement_id": "imp_keep",
                        "candidate_id": "candidate_keep",
                        "approved_action": "targeted_rerun",
                        "approval_source": "api",
                        "approved_at": "2026-06-22T00:00:00+00:00",
                        "approved_by": "operator-a",
                        "source_packet_id": "packet_2079",
                        "rerun_scope": {"start_frame": 4, "end_frame": 6},
                    },
                    {
                        "approval_id": "approval_skip",
                        "improvement_id": "imp_skip",
                        "candidate_id": "candidate_skip",
                        "approved_action": "targeted_rerun",
                        "approval_source": "api",
                        "approved_at": "2026-06-22T00:00:00+00:00",
                        "approved_by": "operator-a",
                        "source_packet_id": "packet_skip",
                        "rerun_scope": {"start_frame": 20, "end_frame": 30},
                    },
                ],
            },
        )
        parent_run = self.service.list_runs()[0]
        watched_paths = [
            parent_output_dir / "ball_track.csv",
            parent_output_dir / "ball_track.cleaned.csv",
            parent_output_dir / "follow_cam.mp4",
            Path(parent_run["config_path"]),
        ]
        before = {path: self.file_fingerprint(path) for path in watched_paths}

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args
                self._alive = False

            def start(self) -> None:
                self._alive = True
                try:
                    self._target(*self._args)
                finally:
                    self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.run_high_recall_windows",
                return_value={
                    "windows": [{"start_frame": 4, "end_frame": 6}],
                    "execution": {"status": "succeeded"},
                },
            ) as rerun,
        ):
            created = self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_keep"],
                    "output_dir_name": "approved_child_run",
                }
            )

        child = self.service.get_run(created["run_id"])
        child_output_dir = Path(child["output_dir"])
        selected_artifact = json.loads(
            (child_output_dir / "ai_improvement_approved_actions.json").read_text(encoding="utf-8")
        )
        child_config = yaml.safe_load((child_output_dir / "approved_recovery_config.yaml").read_text(encoding="utf-8"))
        runner_config = rerun.call_args.args[0]

        self.assertEqual("completed", child["status"])
        self.assertEqual(parent_run["run_id"], child["parent_run_id"])
        self.assertEqual(["approval_keep"], [item["approval_id"] for item in selected_artifact["approved_actions"]])
        self.assertEqual({"kept": True}, selected_artifact["metadata"])
        self.assertTrue((child_output_dir / "ball_track.csv").exists())
        self.assertTrue((child_output_dir / "ball_track.cleaned.csv").exists())
        self.assertEqual(
            (child_output_dir / "approved_recovery_config.yaml").resolve(),
            Path(child["config_path"]).resolve(),
        )
        self.assertTrue(child_config["high_recall_windows"]["approved_only"])
        self.assertEqual(0, child_config["high_recall_windows"]["margin_frames"])
        self.assertEqual(0, child_config["high_recall_windows"]["merge_gap_frames"])
        self.assertFalse(child_config["postprocess"]["enabled"])
        self.assertFalse(child_config["follow_cam"]["enabled"])
        self.assertFalse(child_config["temporal_chunks"]["enabled"])
        self.assertTrue(runner_config.high_recall_windows.enabled)
        self.assertTrue(runner_config.high_recall_windows.approved_only)
        self.assertEqual(3, runner_config.high_recall_windows.max_total_frames)
        self.assertFalse(runner_config.postprocess.enabled)
        self.assertFalse(runner_config.follow_cam.enabled)
        self.assertFalse(runner_config.temporal_chunks.enabled)
        self.assertEqual(before, {path: self.file_fingerprint(path) for path in watched_paths})

    def test_approved_child_run_executes_selected_localize_ball_roi_with_clamped_roi(self) -> None:
        parent_output_dir = self.create_output_bundle("kept_baseline")
        custom_config = build_sample_config("./outputs/kept_baseline")
        custom_config["output"] = {"csv_name": "custom_track.csv", "debug_jsonl_name": "debug.jsonl"}
        self.write_yaml("config/default.yaml", custom_config)
        self.write_csv(
            "outputs/kept_baseline/ball_track.csv",
            [
                {"Frame": frame, "X": "", "Y": "", "Confidence": "0.0000", "Status": "Lost"}
                for frame in range(2049, 2545)
            ],
        )
        self.write_csv(
            "outputs/kept_baseline/custom_track.csv",
            [
                {"Frame": frame, "X": "", "Y": "", "Confidence": "0.0000", "Status": "Lost"}
                for frame in range(2049, 2545)
            ],
        )
        self.write_csv(
            "outputs/kept_baseline/ball_track.cleaned.csv",
            [
                {"Frame": frame, "X": "", "Y": "", "Confidence": "0.0000", "Status": "Lost"}
                for frame in range(2049, 2545)
            ],
        )
        self.write_json(
            "outputs/kept_baseline/metrics_report.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-06-22T00:00:00+00:00",
                "tracks": {
                    "raw": {"frame_count": 3000},
                    "cleaned": {"frame_count": 3000},
                },
            },
        )
        self.write_json(
            "outputs/kept_baseline/review_packets.json",
            {
                "packets": [
                    {
                        "packet_id": "packet_2079",
                        "source": {"kind": "test", "start_frame": 2049, "end_frame": 2544},
                        "window": {"start_frame": 2049, "end_frame": 2544},
                    },
                    {
                        "packet_id": "packet_skip",
                        "source": {"kind": "test", "start_frame": 100, "end_frame": 120},
                        "window": {"start_frame": 100, "end_frame": 120},
                    },
                ]
            },
        )
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "source_report": "ai_improvement_report.json",
                "approved_actions": [
                    {
                        "approval_id": "approval_keep",
                        "improvement_id": "imp_keep",
                        "candidate_id": "candidate_keep",
                        "approved_action": "localize_ball_roi",
                        "approval_source": "api",
                        "approved_at": "2026-06-22T00:00:00+00:00",
                        "approved_by": "operator-a",
                        "start_frame": 2049,
                        "end_frame": 2544,
                        "source_packet_id": "packet_2079",
                        "match_ball_confirmed": True,
                        "local_search_roi": {
                            "coordinate_space": "image",
                            "frame": 2079,
                            "x": 5700,
                            "y": 1390,
                            "width": 120,
                            "height": 80,
                            "confidence": 0.74,
                        },
                    },
                    {
                        "approval_id": "approval_skip",
                        "improvement_id": "imp_skip",
                        "candidate_id": "candidate_skip",
                        "approved_action": "localize_ball_roi",
                        "approval_source": "api",
                        "approved_at": "2026-06-22T00:00:00+00:00",
                        "approved_by": "operator-a",
                        "start_frame": 10,
                        "end_frame": 12,
                        "source_packet_id": "packet_skip",
                        "local_search_roi": {
                            "coordinate_space": "image",
                            "frame": 11,
                            "x": 120,
                            "y": 40,
                            "width": 80,
                            "height": 50,
                            "confidence": 0.72,
                        },
                    },
                ],
            },
        )
        parent_run = self.service.list_runs()[0]
        watched_paths = [
            parent_output_dir / "ball_track.csv",
            parent_output_dir / "ball_track.cleaned.csv",
            parent_output_dir / "follow_cam.mp4",
            Path(parent_run["config_path"]),
        ]
        before = {path: self.file_fingerprint(path) for path in watched_paths}
        observed: dict[str, object] = {}

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args
                self._alive = False

            def start(self) -> None:
                self._alive = True
                try:
                    self._target(*self._args)
                finally:
                    self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        def fake_high_recall_runner(config, **_kwargs):
            config.mock.enabled = True
            config.mock.frame_width = 5760
            config.mock.frame_height = 1440
            selected_artifact = json.loads(
                (config.output_dir / "ai_improvement_approved_actions.json").read_text(encoding="utf-8")
            )
            windows = approved_action_windows_from_report(selected_artifact, mode="sahi")
            window_config = build_high_recall_window_config(
                config,
                windows[0],
                config.output_dir / "high_recall_windows" / "window_000",
            )
            candidate_rows = ["Frame,X,Y,Confidence,Status"]
            candidate_rows.extend(f"{frame},5700,1390,0.9000,Detected" for frame in range(2049, 2545))
            (config.output_dir / "custom_track.csv").write_text("\n".join(candidate_rows) + "\n", encoding="utf-8")
            observed["window_config_roi"] = window_config.filtering.roi
            observed["window"] = windows[0]
            return {
                "windows": windows,
                "execution": {"status": "succeeded"},
            }

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.run_high_recall_windows", side_effect=fake_high_recall_runner
            ) as rerun,
        ):
            created = self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_keep"],
                    "output_dir_name": "approved_localize_child_run",
                }
            )

        child = self.service.get_run(created["run_id"])
        child_output_dir = Path(child["output_dir"])
        expected_candidate_dir = parent_output_dir / "ai_candidates" / "missing_ball" / "candidate_keep"
        selected_artifact = json.loads(
            (child_output_dir / "ai_improvement_approved_actions.json").read_text(encoding="utf-8")
        )
        child_config = yaml.safe_load((child_output_dir / "approved_recovery_config.yaml").read_text(encoding="utf-8"))
        runner_config = rerun.call_args.args[0]

        self.assertEqual("completed", child["status"])
        self.assertEqual(expected_candidate_dir.resolve(), child_output_dir.resolve())
        self.assertEqual(["approval_keep"], [item["approval_id"] for item in selected_artifact["approved_actions"]])
        self.assertEqual("candidate_keep", selected_artifact["approved_actions"][0]["candidate_id"])
        self.assertEqual("localize_ball_roi", selected_artifact["approved_actions"][0]["approved_action"])
        self.assertTrue((child_output_dir / "custom_track.csv").exists())
        self.assertEqual(
            (child_output_dir / "approved_recovery_config.yaml").resolve(), Path(child["config_path"]).resolve()
        )
        self.assertTrue(child_config["high_recall_windows"]["approved_only"])
        self.assertEqual(496, runner_config.high_recall_windows.max_total_frames)
        self.assertEqual(3000, rerun.call_args.kwargs["source_total_frames"])
        self.assertEqual((5668, 1358, 5760, 1440), observed["window_config_roi"])
        self.assertEqual([5668, 1358, 5760, 1440], observed["window"]["effective_roi"])
        self.assertEqual("candidate_keep", observed["window"]["candidate_id"])
        self.assertTrue((child_output_dir / "missing_ball_recovery_comparison.json").exists())
        registry = json.loads((parent_output_dir / "ai_candidate_registry.json").read_text(encoding="utf-8"))
        self.assertEqual(1, registry["summary"]["candidate_count"])
        self.assertEqual("candidate_keep", registry["candidates"][0]["candidate_id"])
        self.assertEqual(
            "ai_candidates/missing_ball/candidate_keep/missing_ball_recovery_comparison.json",
            registry["candidates"][0]["comparison_report"],
        )
        self.assertEqual(
            "ai_candidates/missing_ball/candidate_keep",
            registry["candidates"][0]["candidate_dir"],
        )
        self.assertCountEqual(
            [
                "ai_candidates/missing_ball/candidate_keep/custom_track.csv",
                "ai_candidates/missing_ball/candidate_keep/ball_track.csv",
                "ai_candidates/missing_ball/candidate_keep/ball_track.cleaned.csv",
                "ai_candidates/missing_ball/candidate_keep/missing_ball_recovery_comparison.json",
                "ai_candidates/missing_ball/candidate_keep/candidate_manifest.json",
                "ai_candidates/missing_ball/candidate_keep/ball_audit.json",
                "ai_candidates/missing_ball/candidate_keep/metrics_report.json",
                "ai_candidates/missing_ball/candidate_keep/run_manifest.json",
                "ai_candidates/missing_ball/candidate_keep/recovery_stitch_report.json",
                "ai_candidates/missing_ball/candidate_keep/ai_improvement_approved_actions.json",
                "ai_candidates/missing_ball/candidate_keep/approved_recovery_config.yaml",
            ],
            registry["candidates"][0]["candidate_artifacts"],
        )
        candidate_manifest = json.loads((child_output_dir / "candidate_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual("candidate_keep", candidate_manifest["candidate_id"])
        self.assertEqual("missing_ball", candidate_manifest["problem_type"])
        self.assertEqual(["approval_keep"], candidate_manifest["source_approval_ids"])
        self.assertEqual({"start_frame": 2049, "end_frame": 2544}, candidate_manifest["frame_window"])
        self.assertEqual(["packet_2079"], candidate_manifest["evidence_ids"]["source_packet_ids"])
        self.assertIn(
            "ai_candidates/missing_ball/candidate_keep/candidate_manifest.json",
            candidate_manifest["generated_artifacts"],
        )
        self.assertEqual(
            "ai_candidates/missing_ball/candidate_keep/recovery_stitch_report.json",
            candidate_manifest["stitch_report"],
        )
        comparison = json.loads(
            (child_output_dir / "missing_ball_recovery_comparison.json").read_text(encoding="utf-8")
        )
        self.assertEqual("pass", comparison["summary"]["status"], comparison["checks"])
        roi_check = next(check for check in comparison["checks"] if check["name"] == "localize_roi_plausibility")
        self.assertEqual({"x": 5668.0, "y": 1358.0, "right": 5760.0, "bottom": 1440.0}, roi_check["results"][0]["roi"])
        self.assertEqual(before, {path: self.file_fingerprint(path) for path in watched_paths})

    def test_approved_child_candidate_audit_ignores_copied_cleaned_track(self) -> None:
        output_dir = self.repo_root / "outputs" / "candidate_audit"
        output_dir.mkdir(parents=True)
        self.write_csv(
            "outputs/candidate_audit/ball_track.csv",
            [
                {"Frame": frame, "X": 100 + frame, "Y": 200 + frame, "Confidence": "0.9000", "Status": "Detected"}
                for frame in range(10, 61)
            ],
        )
        self.write_csv(
            "outputs/candidate_audit/ball_track.cleaned.csv",
            [
                {
                    "Frame": frame,
                    "X": 900 if frame == 35 else 100 + frame,
                    "Y": 950 if frame == 35 else 200 + frame,
                    "Confidence": "0.9000",
                    "Status": "Detected",
                }
                for frame in range(10, 61)
            ],
        )
        config = load_config(self.repo_root / "config" / "default.yaml")
        config.output_dir = output_dir

        self.service._write_approved_child_candidate_audit(config)
        audit = json.loads((output_dir / "ball_audit.json").read_text(encoding="utf-8"))

        self.assertEqual(["raw"], [source["name"] for source in audit["sources"]])
        self.assertFalse(any(event["type"] == "large_jump" for event in audit["review_events"]))

    def test_approved_child_run_rejects_full_video_localize_ball_roi_before_output(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_full")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "source_report": "ai_improvement_report.json",
                "approved_actions": [
                    {
                        "approval_id": "approval_full",
                        "improvement_id": "imp_full",
                        "candidate_id": "candidate_full",
                        "approved_action": "localize_ball_roi",
                        "approval_source": "api",
                        "approved_at": "2026-06-22T00:00:00+00:00",
                        "approved_by": "operator-a",
                        "start_frame": 0,
                        "end_frame": 2,
                        "source_packet_id": "packet_full",
                        "local_search_roi": {
                            "coordinate_space": "image",
                            "frame": 1,
                            "x": 120,
                            "y": 40,
                            "width": 80,
                            "height": 50,
                            "confidence": 0.72,
                        },
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "full-video localize_ball_roi"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_full"],
                    "output_dir_name": "approved_full_video_localize",
                }
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "approved_full_video_localize").exists())

    def test_approved_child_run_rejects_split_full_video_localize_before_output(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_a", "packet_b")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_a",
                        "improvement_id": "imp_a",
                        "candidate_id": "candidate_a",
                        "approved_action": "localize_ball_roi",
                        "start_frame": 0,
                        "end_frame": 1,
                        "source_packet_id": "packet_a",
                        "local_search_roi": {
                            "coordinate_space": "image",
                            "frame": 0,
                            "x": 10,
                            "y": 10,
                            "width": 20,
                            "height": 20,
                            "confidence": 0.72,
                        },
                    },
                    {
                        "approval_id": "approval_b",
                        "improvement_id": "imp_b",
                        "candidate_id": "candidate_b",
                        "approved_action": "localize_ball_roi",
                        "start_frame": 2,
                        "end_frame": 2,
                        "source_packet_id": "packet_b",
                        "local_search_roi": {
                            "coordinate_space": "image",
                            "frame": 2,
                            "x": 80,
                            "y": 40,
                            "width": 20,
                            "height": 20,
                            "confidence": 0.72,
                        },
                    },
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "full-video localize_ball_roi"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_a", "approval_b"],
                    "output_dir_name": "approved_split_full_video_localize",
                }
            )

        self.assertFalse(
            (self.repo_root / "outputs" / "runs" / "input" / "approved_split_full_video_localize").exists()
        )

    def test_approved_child_run_rejects_localize_roi_frame_outside_source_clamped_window_before_output(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_late")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_late",
                        "improvement_id": "imp_late",
                        "candidate_id": "candidate_late",
                        "approved_action": "localize_ball_roi",
                        "start_frame": 1,
                        "end_frame": 10,
                        "source_packet_id": "packet_late",
                        "local_search_roi": {
                            "coordinate_space": "image",
                            "frame": 5,
                            "x": 80,
                            "y": 40,
                            "width": 20,
                            "height": 20,
                            "confidence": 0.72,
                        },
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "source-clamped frame window"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_late"],
                    "output_dir_name": "approved_clamped_invalid_localize",
                }
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "approved_clamped_invalid_localize").exists())

    def test_approved_child_artifact_only_custom_artifact_uses_selected_action_and_preserves_metadata(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        custom_artifact = self.write_json(
            "outputs/kept_baseline/approvals/custom_actions.json",
            {
                "schema_version": "1.0",
                "source_report": "custom_report.json",
                "metadata": {"mode": "artifact-only"},
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "approval_source": "api",
                        "approved_at": "2026-06-22T00:00:00+00:00",
                        "approved_by": "operator-a",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 1},
                    },
                    {
                        "approval_id": "approval_manual",
                        "improvement_id": "imp_manual",
                        "approved_action": "manual_review",
                        "approval_source": "api",
                        "approved_at": "2026-06-22T00:00:00+00:00",
                        "approved_by": "operator-a",
                    },
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        class PassiveThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._alive = False

            def start(self) -> None:
                self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        with mock.patch("football_tracking.api.service.threading.Thread", PassiveThread):
            created = self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_actions_artifact_name": "approvals/custom_actions.json",
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "artifact_only_child",
                }
            )

        child_artifact_path = Path(created["output_dir"]) / "ai_improvement_approved_actions.json"
        child_artifact = json.loads(child_artifact_path.read_text(encoding="utf-8"))

        self.assertEqual("queued", created["status"])
        self.assertEqual(["approval_001"], [item["approval_id"] for item in child_artifact["approved_actions"]])
        self.assertEqual({"mode": "artifact-only"}, child_artifact["metadata"])
        self.assertEqual("custom_report.json", child_artifact["source_report"])
        self.assertEqual(str(custom_artifact), child_artifact["source_approved_actions_path"])

    def test_approved_child_custom_artifact_requires_explicit_action_ids(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_json(
            "outputs/kept_baseline/approvals/custom_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "rerun_scope": {"start_frame": 1, "end_frame": 1},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "explicit approved_action_id"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_actions_artifact_name": "approvals/custom_actions.json",
                    "output_dir_name": "implicit_custom_child",
                }
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "implicit_custom_child").exists())

    def test_approved_child_rejects_duplicate_approval_ids(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001", "packet_002")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 1},
                    },
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_002",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_002",
                        "rerun_scope": {"start_frame": 2, "end_frame": 2},
                    },
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "Duplicate approved action IDs"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "duplicate_approval_child",
                }
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "duplicate_approval_child").exists())

    def test_approved_child_rejects_unsafe_candidate_id_before_output(self) -> None:
        parent_output_dir = self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "abc..def",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "candidate_id"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "unsafe_candidate_child",
                }
            )

        self.assertFalse((parent_output_dir / "ai_candidates" / "missing_ball" / "abc..def").exists())
        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "unsafe_candidate_child").exists())

    def test_missing_ball_candidate_output_rejects_symlink_escape(self) -> None:
        parent_output_dir = self.create_output_bundle("kept_baseline")
        outside_dir = self.repo_root / "outside_candidates"
        outside_dir.mkdir()
        link_parent = parent_output_dir / "ai_candidates"
        link_parent.mkdir()
        link_path = link_parent / "missing_ball"
        try:
            link_path.symlink_to(outside_dir, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Directory symlink unavailable: {exc}")

        with self.assertRaisesRegex(ValueError, "parent output directory"):
            self.service._missing_ball_candidate_output_dir(parent_output_dir, "candidate_001")

    def test_approved_child_rejects_windows_reserved_candidate_id_before_output(self) -> None:
        parent_output_dir = self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "CON",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "candidate_id"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "reserved_candidate_child",
                }
            )

        self.assertFalse((parent_output_dir / "ai_candidates" / "missing_ball" / "CON").exists())

    def test_approved_child_rejects_unsafe_output_csv_name_before_output(self) -> None:
        self.create_output_bundle("kept_baseline")
        unsafe_config = build_sample_config("./outputs/kept_baseline")
        unsafe_config["output"] = {"csv_name": "../evil.csv", "debug_jsonl_name": "debug.jsonl"}
        self.write_yaml("config/default.yaml", unsafe_config)
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 1},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "output.csv_name"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "unsafe_csv_child",
                }
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "unsafe_csv_child").exists())

    def test_approved_child_rejects_frame_budget_over_config_limit_before_output(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_huge")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_huge",
                        "improvement_id": "imp_huge",
                        "candidate_id": "candidate_huge",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_huge",
                        "rerun_scope": {"start_frame": 0, "end_frame": 1800},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "frame budget"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_huge"],
                    "output_dir_name": "huge_budget_child",
                }
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "huge_budget_child").exists())

    def test_approved_child_rejects_fractional_frame_before_output_dir_creation(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_bad")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_bad",
                        "improvement_id": "imp_bad",
                        "candidate_id": "candidate_bad",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_bad",
                        "rerun_scope": {"start_frame": 1.5, "end_frame": 4},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "integer start_frame"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_bad"],
                    "output_dir_name": "bad_fractional_child",
                }
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "bad_fractional_child").exists())

    def test_approved_child_rejects_unsafe_output_dir_name_before_output_dir_creation(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(ValueError, "output_dir_name"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "..",
                }
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input").exists())

    def test_approved_child_rejects_active_run_before_output_dir_creation(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        class ReservedThread:
            def is_alive(self) -> bool:
                return False

        self.service._active_threads["other_run"] = ReservedThread()  # type: ignore[assignment]
        self.service._cancel_events["other_run"] = threading.Event()

        with self.assertRaisesRegex(RuntimeError, "Another run is already active"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "blocked_active_child",
                }
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "blocked_active_child").exists())

    def test_approved_child_existing_empty_output_dir_is_not_deleted(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]
        existing_dir = self.repo_root / "outputs" / "kept_baseline" / "ai_candidates" / "missing_ball" / "candidate_001"
        existing_dir.mkdir(parents=True)

        with self.assertRaises(FileExistsError):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "existing_empty_child",
                }
            )

        self.assertTrue(existing_dir.exists())
        self.assertEqual([], list(existing_dir.iterdir()))

    def test_approved_child_no_executable_runner_windows_marks_failed(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args

            def start(self) -> None:
                self._target(*self._args)

            def is_alive(self) -> bool:
                return False

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.run_high_recall_windows",
                return_value={"windows": [], "execution": {"status": "skipped"}},
            ),
        ):
            created = self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "no_windows_child",
                }
            )

        child = self.service.get_run(created["run_id"])
        self.assertEqual("failed", child["status"])
        self.assertIn("no executable windows", child["error"])

    def test_approved_child_artifact_failure_does_not_register_parent_candidate(self) -> None:
        parent_output_dir = self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args

            def start(self) -> None:
                self._target(*self._args)

            def is_alive(self) -> bool:
                return False

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.run_high_recall_windows",
                return_value={"windows": [{"start_frame": 1, "end_frame": 2}], "execution": {"status": "succeeded"}},
            ),
            mock.patch.object(
                self.service,
                "_write_run_manifest_and_metrics_preserving_candidate_audit",
                return_value="artifact failed",
            ),
        ):
            created = self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "artifact_failed_child",
                }
            )

        child = self.service.get_run(created["run_id"])
        child_output_dir = Path(child["output_dir"])
        self.assertEqual("failed", child["status"])
        self.assertEqual("artifact failed", child["error"])
        self.assertTrue((child_output_dir / "missing_ball_recovery_comparison.json").exists())
        self.assertFalse((parent_output_dir / "ai_candidate_registry.json").exists())

    def test_approved_child_rejects_existing_run_id_even_with_different_candidate_id(self) -> None:
        parent_output_dir = self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001", "packet_002")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    },
                    {
                        "approval_id": "approval_002",
                        "improvement_id": "imp_002",
                        "candidate_id": "candidate_002",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_002",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    },
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args

            def start(self) -> None:
                self._target(*self._args)

            def is_alive(self) -> bool:
                return False

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.run_high_recall_windows",
                return_value={"windows": [{"start_frame": 1, "end_frame": 2}], "execution": {"status": "succeeded"}},
            ),
        ):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "same_child_run_id",
                }
            )

        with self.assertRaisesRegex(ValueError, "Run already exists"):
            self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_002"],
                    "output_dir_name": "same_child_run_id",
                }
            )

        self.assertTrue((parent_output_dir / "ai_candidates" / "missing_ball" / "candidate_001").exists())
        self.assertFalse((parent_output_dir / "ai_candidates" / "missing_ball" / "candidate_002").exists())

    def test_approved_child_failed_runner_still_reports_parent_mutation(self) -> None:
        parent_output = self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args

            def start(self) -> None:
                self._target(*self._args)

            def is_alive(self) -> bool:
                return False

        def mutate_parent_and_fail(*args, **kwargs):
            (parent_output / "follow_cam.mp4").write_text("mutated", encoding="utf-8")
            raise RuntimeError("runner failed")

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch("football_tracking.api.service.run_high_recall_windows", side_effect=mutate_parent_and_fail),
        ):
            created = self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "mutated_parent_child",
                }
            )

        child = self.service.get_run(created["run_id"])
        self.assertEqual("failed", child["status"])
        self.assertIn("runner failed", child["error"])
        self.assertIn("Parent run artifact changed", child["error"])

    def test_approved_child_detects_parent_artifact_created_during_run(self) -> None:
        parent_output = self.create_output_bundle("kept_baseline")
        self.assertFalse((parent_output / "highlight.mp4").exists())
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args

            def start(self) -> None:
                self._target(*self._args)

            def is_alive(self) -> bool:
                return False

        def create_parent_highlight(*args, **kwargs):
            (parent_output / "highlight.mp4").write_text("new parent highlight", encoding="utf-8")
            return {"windows": [{"start_frame": 1, "end_frame": 2}], "execution": {"status": "succeeded"}}

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch("football_tracking.api.service.run_high_recall_windows", side_effect=create_parent_highlight),
        ):
            created = self.service.create_run(
                {
                    "parent_run_id": parent_run["run_id"],
                    "approved_action_ids": ["approval_001"],
                    "output_dir_name": "created_parent_artifact_child",
                }
            )

        child = self.service.get_run(created["run_id"])
        self.assertEqual("failed", child["status"])
        self.assertIn("highlight.mp4", child["error"])

    def test_approved_child_thread_start_failure_cleans_registry_and_output(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_review_packets("kept_baseline", "packet_001")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_001",
                        "improvement_id": "imp_001",
                        "candidate_id": "candidate_001",
                        "approved_action": "targeted_rerun",
                        "source_packet_id": "packet_001",
                        "rerun_scope": {"start_frame": 1, "end_frame": 2},
                    }
                ],
            },
        )
        parent_run = self.service.list_runs()[0]

        class FailingStartThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                pass

            def start(self) -> None:
                raise RuntimeError("thread start failed")

            def is_alive(self) -> bool:
                return False

        with mock.patch("football_tracking.api.service.threading.Thread", FailingStartThread):
            with self.assertRaisesRegex(RuntimeError, "thread start failed"):
                self.service.create_run(
                    {
                        "parent_run_id": parent_run["run_id"],
                        "approved_action_ids": ["approval_001"],
                        "output_dir_name": "thread_start_failed_child",
                    }
                )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "thread_start_failed_child").exists())
        self.assertEqual([], [run for run in self.service.list_runs() if run["run_id"] == "thread_start_failed_child"])
        self.assertNotIn("thread_start_failed_child", self.service._active_threads)
        self.assertNotIn("thread_start_failed_child", self.service._cancel_events)

    def test_parent_candidate_registry_corrupt_is_not_overwritten_by_child_registration(self) -> None:
        parent_output_dir = self.create_output_bundle("kept_baseline")
        registry_path = parent_output_dir / "ai_candidate_registry.json"
        registry_path.write_text("{corrupt json", encoding="utf-8")
        before = registry_path.read_text(encoding="utf-8")
        candidate_output_dir = parent_output_dir / "ai_candidates" / "missing_ball" / "candidate_001"
        candidate_output_dir.mkdir(parents=True)
        self.write_csv(
            "outputs/kept_baseline/ai_candidates/missing_ball/candidate_001/ball_track.csv",
            [{"Frame": 1, "X": 15, "Y": 25, "Confidence": "0.9000", "Status": "Detected"}],
        )
        comparison_path = candidate_output_dir / "missing_ball_recovery_comparison.json"
        comparison_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "candidate_id": "candidate_001",
                    "problem_type": "missing_ball",
                    "baseline": {"path": str(parent_output_dir / "ball_track.csv")},
                    "candidate": {"path": str(candidate_output_dir / "ball_track.csv")},
                    "approval": {"approval_id": "approval_001"},
                    "summary": {"status": "pass"},
                    "checks": [],
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaisesRegex(RuntimeError, "ai_candidate_registry.json"):
            self.service._register_approved_child_missing_ball_candidate(
                parent_output_dir=parent_output_dir,
                candidate_output_dir=candidate_output_dir,
                comparison_path=comparison_path,
                candidate_id="candidate_001",
            )

        self.assertEqual(before, registry_path.read_text(encoding="utf-8"))

    def test_create_follow_cam_render_creates_standalone_deliverable_task(self) -> None:
        self.create_output_bundle("kept_baseline")
        source_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args
                self._alive = False

            def start(self) -> None:
                self._alive = True
                try:
                    self._target(*self._args)
                finally:
                    self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        class FakeFollowCamGenerator:
            def __init__(self, app_config) -> None:
                self.app_config = app_config

            def run(self) -> None:
                output_dir = self.app_config.output_dir
                (output_dir / self.app_config.follow_cam.output_video_name).write_text("deliverable", encoding="utf-8")
                (output_dir / self.app_config.follow_cam.camera_path_name).write_text(
                    "Frame,CenterX,CenterY\n0,100,200\n",
                    encoding="utf-8",
                )
                report = {
                    "track_source": "cleaned",
                    "target_resolution": [
                        self.app_config.follow_cam.target_width,
                        self.app_config.follow_cam.target_height,
                    ],
                    "mean_crop_height": 980.0,
                    "status_counts": {"Detected": 2, "Lost": 1},
                }
                (output_dir / self.app_config.follow_cam.report_name).write_text(
                    json.dumps(report, ensure_ascii=False),
                    encoding="utf-8",
                )

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch("football_tracking.api.service.FollowCamGenerator", FakeFollowCamGenerator),
        ):
            created_run = self.service.create_follow_cam_render(source_run["run_id"], {})

        completed_run = self.service.get_run(created_run["run_id"])

        self.assertEqual("follow_cam_render", completed_run["source"])
        self.assertEqual(source_run["run_id"], completed_run["parent_run_id"])
        self.assertEqual("completed", completed_run["status"])
        self.assertFalse(completed_run["modules_enabled"]["postprocess"])
        self.assertTrue(completed_run["modules_enabled"]["follow_cam"])
        self.assertEqual([1920, 1080], completed_run["stats"]["follow_cam"]["target_resolution"])
        self.assertIn("deliverable_16x9.mp4", {artifact["name"] for artifact in completed_run["artifacts"]})
        self.assertTrue((Path(completed_run["output_dir"]) / "ball_track.cleaned.csv").exists())
        self.assertTrue((Path(completed_run["output_dir"]) / "run_manifest.json").exists())
        self.assertTrue((Path(completed_run["output_dir"]) / "metrics_report.json").exists())
        self.assertIn("/outputs/runs/input/", Path(completed_run["output_dir"]).resolve().as_posix())

    def test_create_follow_cam_render_rejects_tracking_rerun_required_plan(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_json(
            "outputs/kept_baseline/follow_cam_rerender_plan.json",
            {
                "schema_version": "1.0",
                "source": "ai_improvement_approved_action",
                "approval_id": "approval_001",
                "improvement_id": "imp_camera_track",
                "approved_action": "tracking_rerun_before_follow_cam",
                "requires_tracking_rerun": True,
                "tracking_rerun_scope": {"start_frame": 28, "end_frame": 54},
                "reason": "Track rerun is required before follow-cam rerender.",
            },
        )
        source_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(RuntimeError, "requires tracking rerun"):
            self.service.create_follow_cam_render(
                source_run["run_id"],
                {"output_dir_name": "blocked_follow_cam_only"},
            )

        blocked_dir = self.repo_root / "outputs" / "runs" / "input" / "blocked_follow_cam_only"
        self.assertFalse(blocked_dir.exists())

    def test_create_follow_cam_render_rejects_corrupt_rerender_plan(self) -> None:
        self.create_output_bundle("kept_baseline")
        output_dir = self.repo_root / "outputs" / "kept_baseline"
        (output_dir / "follow_cam_rerender_plan.json").write_text("{", encoding="utf-8")
        source_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(RuntimeError, "follow_cam_rerender_plan.json is corrupt"):
            self.service.create_follow_cam_render(
                source_run["run_id"],
                {"output_dir_name": "blocked_follow_cam_corrupt_plan"},
            )

        blocked_dir = self.repo_root / "outputs" / "runs" / "input" / "blocked_follow_cam_corrupt_plan"
        self.assertFalse(blocked_dir.exists())

    def test_create_highlight_render_creates_child_task_from_event_candidate(self) -> None:
        self.create_output_bundle("kept_baseline")
        source_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args
                self._alive = False

            def start(self) -> None:
                self._alive = True
                try:
                    self._target(*self._args)
                finally:
                    self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        calls: list[dict[str, object]] = []

        def fake_render_highlight_clip(
            *,
            input_video: Path,
            output_path: Path,
            start_frame: int,
            end_frame: int,
            progress_callback=None,
            should_cancel=None,
        ) -> dict[str, object]:
            calls.append(
                {
                    "input_video": input_video,
                    "output_path": output_path,
                    "start_frame": start_frame,
                    "end_frame": end_frame,
                    "should_cancel": should_cancel is not None,
                }
            )
            if progress_callback is not None:
                progress_callback({"stage": "render", "current_frame": 0, "total_frames": end_frame - start_frame + 1})
            output_path.write_text("highlight", encoding="utf-8")
            return {"frame_count": end_frame - start_frame + 1, "fps": 6.0}

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.render_highlight_clip",
                fake_render_highlight_clip,
            ),
        ):
            created_run = self.service.create_highlight_render(
                source_run["run_id"],
                {
                    "candidate_id": "cleaned:shot_candidate:0-1",
                    "output_dir_name": "candidate_highlight_run",
                },
            )

        completed_run = self.service.get_run(created_run["run_id"])
        output_dir = Path(completed_run["output_dir"])
        report = json.loads((output_dir / "highlight_report.json").read_text(encoding="utf-8"))

        self.assertEqual("highlight_render", completed_run["source"])
        self.assertEqual(source_run["run_id"], completed_run["parent_run_id"])
        self.assertEqual("completed", completed_run["status"])
        self.assertFalse(completed_run["modules_enabled"]["postprocess"])
        self.assertFalse(completed_run["modules_enabled"]["follow_cam"])
        self.assertEqual(0, calls[0]["start_frame"])
        self.assertEqual(7, calls[0]["end_frame"])
        self.assertEqual("highlight.mp4", Path(calls[0]["output_path"]).name)
        self.assertEqual("cleaned:shot_candidate:0-1", report["candidate_id"])
        self.assertEqual({"start_frame": 0, "end_frame": 7}, report["window"])
        self.assertEqual({"frame_count": 8, "fps": 6.0}, report["renderer"])
        self.assertEqual("candidate_render_window", report["selection_source"])
        self.assertIn("highlight.mp4", {artifact["name"] for artifact in completed_run["artifacts"]})
        self.assertIn("highlight_report.json", {artifact["name"] for artifact in completed_run["artifacts"]})
        self.assertTrue((output_dir / "ball_track.cleaned.csv").exists())
        self.assertTrue((output_dir / "event_candidates.json").exists())
        self.assertTrue((output_dir / "run_manifest.json").exists())
        self.assertTrue((output_dir / "metrics_report.json").exists())

    def test_create_highlight_render_allows_manual_roll_override_for_candidate(self) -> None:
        self.create_output_bundle("kept_baseline")
        source_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args
                self._alive = False

            def start(self) -> None:
                self._alive = True
                try:
                    self._target(*self._args)
                finally:
                    self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        calls: list[dict[str, object]] = []

        def fake_render_highlight_clip(
            *,
            input_video: Path,
            output_path: Path,
            start_frame: int,
            end_frame: int,
            progress_callback=None,
            should_cancel=None,
        ) -> dict[str, object]:
            calls.append({"start_frame": start_frame, "end_frame": end_frame})
            output_path.write_text("highlight", encoding="utf-8")
            return {"frame_count": end_frame - start_frame + 1, "fps": 6.0}

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.render_highlight_clip",
                fake_render_highlight_clip,
            ),
        ):
            created_run = self.service.create_highlight_render(
                source_run["run_id"],
                {
                    "candidate_id": "cleaned:shot_candidate:0-1",
                    "pre_roll_frames": 2,
                    "post_roll_frames": 3,
                    "output_dir_name": "manual_roll_highlight_run",
                },
            )

        completed_run = self.service.get_run(created_run["run_id"])
        report = json.loads((Path(completed_run["output_dir"]) / "highlight_report.json").read_text(encoding="utf-8"))

        self.assertEqual(0, calls[0]["start_frame"])
        self.assertEqual(4, calls[0]["end_frame"])
        self.assertEqual({"start_frame": 0, "end_frame": 4}, report["window"])
        self.assertEqual("manual_candidate_roll", report["selection_source"])
        self.assertTrue(any("minimum post-event tail" in warning for warning in report["warnings"]))

    def test_create_highlight_render_can_use_explicit_approved_ai_window(self) -> None:
        source_output = self.create_output_bundle("kept_baseline")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_highlight_001",
                        "improvement_id": "imp_highlight",
                        "approved_action": "render_suggested_highlight",
                        "approval_source": "api",
                        "approved_at": "2026-06-22T00:00:00+00:00",
                        "approved_by": "operator-a",
                        "candidate_id": "cleaned:shot_candidate:0-1",
                        "clip_action": "extend_tail",
                        "suggested_window": {"start_frame": 0, "end_frame": 30},
                        "provenance": {"source": "ai_improvement", "model": "gpt-improve"},
                    }
                ],
            },
        )
        source_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args
                self._alive = False

            def start(self) -> None:
                self._alive = True
                try:
                    self._target(*self._args)
                finally:
                    self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        calls: list[dict[str, object]] = []

        def fake_render_highlight_clip(
            *,
            input_video: Path,
            output_path: Path,
            start_frame: int,
            end_frame: int,
            progress_callback=None,
            should_cancel=None,
        ) -> dict[str, object]:
            calls.append({"start_frame": start_frame, "end_frame": end_frame})
            output_path.write_text("highlight", encoding="utf-8")
            return {"frame_count": end_frame - start_frame + 1, "fps": 6.0}

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.render_highlight_clip",
                fake_render_highlight_clip,
            ),
        ):
            created_run = self.service.create_highlight_render(
                source_run["run_id"],
                {
                    "approved_action_id": "approval_highlight_001",
                    "output_dir_name": "approved_ai_highlight_run",
                },
            )

        completed_run = self.service.get_run(created_run["run_id"])
        report = json.loads((Path(completed_run["output_dir"]) / "highlight_report.json").read_text(encoding="utf-8"))

        self.assertTrue(source_output.exists())
        self.assertEqual({"start_frame": 0, "end_frame": 30}, report["window"])
        self.assertEqual(30, calls[0]["end_frame"])
        self.assertEqual("approved_ai_suggested_window", report["selection_source"])
        self.assertEqual("approval_highlight_001", report["approval"]["approval_id"])
        self.assertEqual("imp_highlight", report["approval"]["improvement_id"])
        self.assertEqual("ai_improvement_approved_actions.json", report["approval"]["source_approved_actions"])

    def test_create_highlight_render_uses_event_candidate_id_when_candidate_id_is_output_candidate(self) -> None:
        source_output = self.create_output_bundle("kept_baseline")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_highlight_001",
                        "improvement_id": "imp_highlight",
                        "approved_action": "render_suggested_highlight",
                        "approval_source": "api",
                        "approved_at": "2026-06-22T00:00:00+00:00",
                        "approved_by": "operator-a",
                        "candidate_id": "highlight_candidate_001",
                        "event_candidate_id": "cleaned:shot_candidate:0-1",
                        "clip_action": "extend_tail",
                        "suggested_window": {"start_frame": 0, "end_frame": 30},
                        "provenance": {"source": "ai_improvement", "model": "gpt-improve"},
                    }
                ],
            },
        )
        source_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args
                self._alive = False

            def start(self) -> None:
                self._alive = True
                try:
                    self._target(*self._args)
                finally:
                    self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        def fake_render_highlight_clip(
            *,
            input_video: Path,
            output_path: Path,
            start_frame: int,
            end_frame: int,
            progress_callback=None,
            should_cancel=None,
        ) -> dict[str, object]:
            output_path.write_text("highlight", encoding="utf-8")
            return {"frame_count": end_frame - start_frame + 1, "fps": 6.0}

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.render_highlight_clip",
                fake_render_highlight_clip,
            ),
        ):
            created_run = self.service.create_highlight_render(
                source_run["run_id"],
                {
                    "approved_action_id": "approval_highlight_001",
                    "output_dir_name": "approved_ai_highlight_run",
                },
            )

        completed_run = self.service.get_run(created_run["run_id"])
        report = json.loads((Path(completed_run["output_dir"]) / "highlight_report.json").read_text(encoding="utf-8"))

        self.assertTrue(source_output.exists())
        self.assertEqual("highlight_candidate_001", report["candidate_id"])
        self.assertEqual("cleaned:shot_candidate:0-1", report["candidate"]["id"])
        self.assertEqual("approved_ai_suggested_window", report["selection_source"])

    def test_create_highlight_render_clamps_approved_ai_window_to_source_end(self) -> None:
        self.write_video("data/input.mp4")
        self.create_output_bundle("kept_baseline")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_highlight_001",
                        "improvement_id": "imp_highlight",
                        "approved_action": "render_suggested_highlight",
                        "candidate_id": "highlight_candidate_001",
                        "event_candidate_id": "cleaned:shot_candidate:0-1",
                        "clip_action": "extend_tail",
                        "suggested_window": {"start_frame": 0, "end_frame": 30},
                    }
                ],
            },
        )
        source_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args
                self._alive = False

            def start(self) -> None:
                self._alive = True
                try:
                    self._target(*self._args)
                finally:
                    self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        calls: list[dict[str, object]] = []

        def fake_render_highlight_clip(
            *,
            input_video: Path,
            output_path: Path,
            start_frame: int,
            end_frame: int,
            progress_callback=None,
            should_cancel=None,
        ) -> dict[str, object]:
            calls.append({"start_frame": start_frame, "end_frame": end_frame})
            output_path.write_text("highlight", encoding="utf-8")
            return {"frame_count": end_frame - start_frame + 1, "fps": 6.0}

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.render_highlight_clip",
                fake_render_highlight_clip,
            ),
        ):
            created_run = self.service.create_highlight_render(
                source_run["run_id"],
                {
                    "approved_action_id": "approval_highlight_001",
                    "output_dir_name": "approved_ai_clamped_highlight_run",
                },
            )

        completed_run = self.service.get_run(created_run["run_id"])
        report = json.loads((Path(completed_run["output_dir"]) / "highlight_report.json").read_text(encoding="utf-8"))

        self.assertEqual({"start_frame": 0, "end_frame": 11}, calls[0])
        self.assertEqual({"start_frame": 0, "end_frame": 11}, report["window"])
        self.assertFalse(any("minimum post-event tail" in warning for warning in report["warnings"]))

    def test_create_highlight_render_rejects_approved_ai_window_that_excludes_core(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_highlight_core",
                        "improvement_id": "imp_highlight",
                        "approved_action": "render_suggested_highlight",
                        "candidate_id": "cleaned:shot_candidate:0-1",
                        "suggested_window": {"start_frame": 1, "end_frame": 30},
                    }
                ],
            },
        )
        source_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(RuntimeError, "core_window"):
            self.service.create_highlight_render(
                source_run["run_id"],
                {
                    "approved_action_id": "approval_highlight_core",
                    "output_dir_name": "bad_approved_core_highlight",
                },
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "bad_approved_core_highlight").exists())

    def test_create_highlight_render_rejects_approved_ai_window_that_trims_tail(self) -> None:
        self.create_output_bundle("kept_baseline")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_highlight_tail",
                        "improvement_id": "imp_highlight",
                        "approved_action": "adjust_highlight_window",
                        "candidate_id": "cleaned:shot_candidate:0-1",
                        "suggested_window": {"start_frame": 0, "end_frame": 4},
                    }
                ],
            },
        )
        source_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(RuntimeError, "minimum post-event tail"):
            self.service.create_highlight_render(
                source_run["run_id"],
                {
                    "approved_action_id": "approval_highlight_tail",
                    "output_dir_name": "bad_approved_tail_highlight",
                },
            )

        self.assertFalse((self.repo_root / "outputs" / "runs" / "input" / "bad_approved_tail_highlight").exists())

    def test_create_highlight_render_uses_post_buffer_frames_tail_fallback_for_approved_ai_window(self) -> None:
        output_dir = self.create_output_bundle("kept_baseline")
        event_candidates_path = output_dir / "event_candidates.json"
        event_candidates = json.loads(event_candidates_path.read_text(encoding="utf-8"))
        policy = event_candidates["candidates"][0]["buffer_policy"]
        policy.pop("min_tail_frames", None)
        policy.pop("min_post_event_frames", None)
        event_candidates_path.write_text(json.dumps(event_candidates, ensure_ascii=False, indent=2), encoding="utf-8")
        self.write_json(
            "outputs/kept_baseline/ai_improvement_approved_actions.json",
            {
                "schema_version": "1.0",
                "approved_actions": [
                    {
                        "approval_id": "approval_highlight_post_buffer",
                        "improvement_id": "imp_highlight",
                        "approved_action": "render_suggested_highlight",
                        "candidate_id": "cleaned:shot_candidate:0-1",
                        "suggested_window": {"start_frame": 0, "end_frame": 4},
                    }
                ],
            },
        )
        source_run = self.service.list_runs()[0]

        with self.assertRaisesRegex(RuntimeError, "minimum post-event tail"):
            self.service.create_highlight_render(
                source_run["run_id"],
                {
                    "approved_action_id": "approval_highlight_post_buffer",
                    "output_dir_name": "bad_approved_post_buffer_highlight",
                },
            )

        self.assertFalse(
            (self.repo_root / "outputs" / "runs" / "input" / "bad_approved_post_buffer_highlight").exists()
        )

    def test_create_highlight_render_creates_child_task_from_frame_window(self) -> None:
        self.create_output_bundle("kept_baseline")
        source_run = self.service.list_runs()[0]

        class ImmediateThread:
            def __init__(self, *, target, args, name, daemon) -> None:
                self._target = target
                self._args = args
                self._alive = False

            def start(self) -> None:
                self._alive = True
                try:
                    self._target(*self._args)
                finally:
                    self._alive = False

            def is_alive(self) -> bool:
                return self._alive

        calls: list[dict[str, object]] = []

        def fake_render_highlight_clip(
            *,
            input_video: Path,
            output_path: Path,
            start_frame: int,
            end_frame: int,
            progress_callback=None,
            should_cancel=None,
        ) -> dict[str, object]:
            calls.append(
                {
                    "input_video": input_video,
                    "output_path": output_path,
                    "start_frame": start_frame,
                    "end_frame": end_frame,
                }
            )
            output_path.write_text("highlight", encoding="utf-8")
            return {"frame_count": end_frame - start_frame + 1, "fps": 6.0}

        with (
            mock.patch("football_tracking.api.service.threading.Thread", ImmediateThread),
            mock.patch(
                "football_tracking.api.service.render_highlight_clip",
                fake_render_highlight_clip,
            ),
        ):
            created_run = self.service.create_highlight_render(
                source_run["run_id"],
                {
                    "start_frame": 2,
                    "end_frame": 4,
                    "output_dir_name": "manual_highlight_run",
                    "output_video_name": "manual_clip.mp4",
                },
            )

        completed_run = self.service.get_run(created_run["run_id"])
        report = json.loads((Path(completed_run["output_dir"]) / "highlight_report.json").read_text(encoding="utf-8"))

        self.assertEqual("completed", completed_run["status"])
        self.assertEqual(2, calls[0]["start_frame"])
        self.assertEqual(4, calls[0]["end_frame"])
        self.assertEqual("manual_clip.mp4", Path(calls[0]["output_path"]).name)
        self.assertIsNone(report["candidate_id"])
        self.assertEqual({"start_frame": 2, "end_frame": 4}, report["window"])

    def test_create_highlight_render_requires_completed_source_run_and_window(self) -> None:
        active_input = (self.repo_root / "data" / "input.mp4").resolve()
        active_config = (self.repo_root / "config" / "default.yaml").resolve()
        output_dir = self.repo_root / "outputs" / "active_demo"
        output_dir.mkdir(parents=True, exist_ok=True)
        self.service._write_registry(
            {
                "runs": [
                    {
                        "run_id": "active_demo",
                        "source": "api",
                        "status": "running",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "started_at": "2026-01-01T00:00:00+00:00",
                        "completed_at": None,
                        "config_name": "default.yaml",
                        "config_path": str(active_config),
                        "input_video": str(active_input),
                        "parent_run_id": None,
                        "output_dir": str(output_dir.resolve()),
                        "modules_enabled": {"postprocess": True, "follow_cam": False},
                        "artifacts": [],
                        "stats": {},
                        "progress": {"stage": "tracking", "percent": 42.0},
                        "notes": None,
                        "error": None,
                    }
                ]
            }
        )

        with self.assertRaises(RuntimeError):
            self.service.create_highlight_render("active_demo", {"start_frame": 0, "end_frame": 4})

        self.service._write_registry({"runs": []})
        self.create_output_bundle("kept_baseline")
        completed_run = self.service.list_runs()[0]

        with self.assertRaises(RuntimeError):
            self.service.create_highlight_render(completed_run["run_id"], {})
        with self.assertRaises(FileNotFoundError):
            self.service.create_highlight_render(completed_run["run_id"], {"candidate_id": "missing"})
        with self.assertRaises(RuntimeError):
            self.service.create_highlight_render(
                completed_run["run_id"],
                {"start_frame": 0, "end_frame": 4, "output_video_name": "metrics_report.json"},
            )
        with self.assertRaises(RuntimeError):
            self.service.create_highlight_render(
                completed_run["run_id"],
                {"start_frame": 0, "end_frame": 4, "output_video_name": "clips/highlight.mp4"},
            )

    def test_highlight_render_request_validates_selection_and_route_maps_missing_candidate(self) -> None:
        self.create_output_bundle("kept_baseline")
        source_run = self.service.list_runs()[0]

        with self.assertRaises(ValidationError):
            HighlightRenderRequest()
        with self.assertRaises(ValidationError):
            HighlightRenderRequest(start_frame=5, end_frame=4)
        with self.assertRaises(ValidationError):
            HighlightRenderRequest(candidate_id="cleaned:shot_candidate:0-1", start_frame=0, end_frame=4)
        with self.assertRaises(ValidationError):
            HighlightRenderRequest(candidate_id="cleaned:shot_candidate:0-1", approved_action_id="approval_001")

        with self.assertRaises(HTTPException) as raised:
            run_routes.create_highlight_render(
                source_run["run_id"],
                HighlightRenderRequest(candidate_id="missing"),
                self.service,
            )

        self.assertEqual(404, raised.exception.status_code)

    def test_delete_input_video_blocks_active_run_reference(self) -> None:
        active_input = (self.repo_root / "data" / "input.mp4").resolve()
        active_config = (self.repo_root / "config" / "default.yaml").resolve()
        self.service._write_registry(
            {
                "runs": [
                    {
                        "run_id": "active_demo",
                        "status": "running",
                        "input_video": str(active_input),
                        "config_path": str(active_config),
                    }
                ]
            }
        )

        with self.assertRaises(RuntimeError):
            self.service.delete_input_video("input.mp4")

    def test_cancel_run_requests_active_thread_stop(self) -> None:
        active_input = (self.repo_root / "data" / "input.mp4").resolve()
        active_config = (self.repo_root / "config" / "default.yaml").resolve()
        cancel_event = threading.Event()
        self.service._cancel_events["active_demo"] = cancel_event
        self.service._write_registry(
            {
                "runs": [
                    {
                        "run_id": "active_demo",
                        "source": "api",
                        "status": "running",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "started_at": "2026-01-01T00:00:00+00:00",
                        "completed_at": None,
                        "config_name": "default.yaml",
                        "config_path": str(active_config),
                        "input_video": str(active_input),
                        "parent_run_id": None,
                        "output_dir": str((self.repo_root / "outputs" / "active_demo").resolve()),
                        "modules_enabled": {"postprocess": True, "follow_cam": False},
                        "artifacts": [],
                        "stats": {},
                        "progress": {"stage": "tracking", "percent": 42.0},
                        "notes": None,
                        "error": None,
                    }
                ]
            }
        )

        updated = self.service.cancel_run("active_demo")

        self.assertTrue(cancel_event.is_set())
        self.assertEqual("running", updated["status"])
        self.assertEqual("cancelling", updated["progress"]["stage"])
        self.assertEqual(42.0, updated["progress"]["percent"])

    def test_cancel_run_without_active_thread_writes_artifacts(self) -> None:
        active_input = (self.repo_root / "data" / "input.mp4").resolve()
        active_config = (self.repo_root / "config" / "default.yaml").resolve()
        output_dir = self.repo_root / "outputs" / "queued_demo"
        output_dir.mkdir(parents=True, exist_ok=True)
        self.write_csv(
            "outputs/queued_demo/ball_track.csv",
            [
                {"Frame": 0, "X": 10, "Y": 20, "Confidence": "0.9000", "Status": "Detected"},
                {"Frame": 1, "X": "", "Y": "", "Confidence": "0.0000", "Status": "Lost"},
            ],
        )
        self.service._write_registry(
            {
                "runs": [
                    {
                        "run_id": "queued_demo",
                        "source": "api",
                        "status": "queued",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "started_at": None,
                        "completed_at": None,
                        "config_name": "default.yaml",
                        "config_path": str(active_config),
                        "input_video": str(active_input),
                        "parent_run_id": None,
                        "output_dir": str(output_dir.resolve()),
                        "modules_enabled": {"postprocess": True, "follow_cam": False},
                        "artifacts": [],
                        "stats": {},
                        "progress": {"stage": "queued", "percent": 0.0},
                        "notes": None,
                        "error": None,
                    }
                ]
            }
        )

        updated = self.service.cancel_run("queued_demo")

        self.assertEqual("cancelled", updated["status"])
        self.assertTrue((output_dir / "run_manifest.json").exists())
        self.assertTrue((output_dir / "metrics_report.json").exists())
        self.assertIn("metrics_report.json", {artifact["name"] for artifact in updated["artifacts"]})
        self.assertEqual(2, updated["stats"]["raw"]["frame_count"])

    def test_failed_pipeline_run_writes_artifacts(self) -> None:
        active_input = (self.repo_root / "data" / "input.mp4").resolve()
        active_config = (self.repo_root / "config" / "default.yaml").resolve()
        output_dir = self.repo_root / "outputs" / "failed_demo"
        self.service._write_registry(
            {
                "runs": [
                    {
                        "run_id": "failed_demo",
                        "source": "api",
                        "status": "queued",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "started_at": None,
                        "completed_at": None,
                        "config_name": "default.yaml",
                        "config_path": str(active_config),
                        "input_video": str(active_input),
                        "parent_run_id": None,
                        "output_dir": str(output_dir.resolve()),
                        "modules_enabled": {"postprocess": True, "follow_cam": False},
                        "artifacts": [],
                        "stats": {},
                        "progress": {"stage": "queued", "percent": 0.0},
                        "notes": None,
                        "error": None,
                    }
                ]
            }
        )

        class FailingPipeline:
            def __init__(self, app_config) -> None:
                self.app_config = app_config

            def run(self) -> None:
                self.app_config.output_dir.mkdir(parents=True, exist_ok=True)
                (self.app_config.output_dir / "ball_track.csv").write_text(
                    "Frame,X,Y,Confidence,Status\n0,10,20,0.9000,Detected\n",
                    encoding="utf-8",
                )
                raise RuntimeError("pipeline exploded")

        config = load_config(active_config)
        config.output_dir = output_dir
        with mock.patch("football_tracking.api.service.BallTrackingPipeline", FailingPipeline):
            self.service._execute_run("failed_demo", config, threading.Event())

        failed_run = self.service.get_run("failed_demo")
        self.assertEqual("failed", failed_run["status"])
        self.assertIn("pipeline exploded", failed_run["error"])
        self.assertTrue((output_dir / "run_manifest.json").exists())
        self.assertTrue((output_dir / "metrics_report.json").exists())
        self.assertEqual(1, failed_run["stats"]["raw"]["frame_count"])

    def test_execute_run_dispatches_temporal_chunks_when_enabled(self) -> None:
        active_input = (self.repo_root / "data" / "input.mp4").resolve()
        active_config = (self.repo_root / "config" / "default.yaml").resolve()
        output_dir = self.repo_root / "outputs" / "chunked_api_demo"
        self.service._write_registry(
            {
                "runs": [
                    {
                        "run_id": "chunked_api_demo",
                        "source": "api",
                        "status": "queued",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "started_at": None,
                        "completed_at": None,
                        "config_name": "default.yaml",
                        "config_path": str(active_config),
                        "input_video": str(active_input),
                        "parent_run_id": None,
                        "output_dir": str(output_dir.resolve()),
                        "modules_enabled": {"postprocess": True, "follow_cam": False, "temporal_chunks": True},
                        "artifacts": [],
                        "stats": {},
                        "progress": {"stage": "queued", "percent": 0.0},
                        "notes": None,
                        "error": None,
                    }
                ]
            }
        )
        calls: list[dict[str, object]] = []

        def fake_run_temporal_chunks(app_config, progress_callback=None, should_cancel=None) -> None:
            calls.append({"output_dir": app_config.output_dir, "should_cancel": should_cancel})
            self.assertFalse(should_cancel())
            if progress_callback is not None:
                progress_callback(
                    {
                        "stage": "temporal_chunks",
                        "chunk_index": 0,
                        "chunk_count": 2,
                        "current_frame": 1,
                        "total_frames": 3,
                    }
                )
                progress_snapshot = self.service.get_run("chunked_api_demo")["progress"]
                self.assertEqual("temporal_chunks", progress_snapshot["stage"])
                self.assertEqual(0, progress_snapshot["chunk_index"])
                self.assertEqual(2, progress_snapshot["chunk_count"])
            app_config.output_dir.mkdir(parents=True, exist_ok=True)
            (app_config.output_dir / "ball_track.csv").write_text(
                "Frame,X,Y,Confidence,Status\n0,10,20,0.9000,Detected\n",
                encoding="utf-8",
            )
            (app_config.output_dir / "temporal_chunks_report.json").write_text(
                json.dumps(
                    {
                        "chunk_count": 2,
                        "frame_count": 1,
                        "chunks_root_name": app_config.temporal_chunks.output_dir_name,
                        "chunks": [{"index": 0, "name": "chunk_0000"}],
                        "boundary_events": [],
                        "execution": {"status": "succeeded", "mode": "in_process", "effective_workers": 1},
                        "stitch": {"status": "succeeded"},
                    }
                ),
                encoding="utf-8",
            )

        class ForbiddenPipeline:
            def __init__(self, app_config) -> None:
                self.app_config = app_config

            def run(self, *args, **kwargs) -> None:
                raise AssertionError("BallTrackingPipeline should not run when temporal chunks are enabled.")

        config = load_config(active_config)
        config.output_dir = output_dir
        config.temporal_chunks.enabled = True
        config.follow_cam.enabled = False
        with (
            mock.patch(
                "football_tracking.api.service.run_temporal_chunks", side_effect=fake_run_temporal_chunks, create=True
            ),
            mock.patch(
                "football_tracking.api.service.BallTrackingPipeline",
                ForbiddenPipeline,
            ),
        ):
            self.service._execute_run("chunked_api_demo", config, threading.Event())

        completed_run = self.service.get_run("chunked_api_demo")
        self.assertEqual("completed", completed_run["status"])
        self.assertEqual(output_dir.resolve(), calls[0]["output_dir"])
        self.assertTrue(completed_run["modules_enabled"]["temporal_chunks"])
        self.assertEqual(2, completed_run["stats"]["temporal_chunks"]["chunk_count"])
        self.assertIn("temporal_chunks_report.json", {artifact["name"] for artifact in completed_run["artifacts"]})

    def test_delete_config_and_input_video_remove_files(self) -> None:
        deleted_video = self.service.delete_input_video("clip.mov")
        deleted_config = self.service.delete_config("alt.yaml")

        self.assertTrue(deleted_video["deleted"])
        self.assertTrue(deleted_config["deleted"])
        self.assertFalse((self.repo_root / "data" / "clip.mov").exists())
        self.assertFalse((self.repo_root / "config" / "alt.yaml").exists())

    def test_delete_run_output_removes_output_folder_and_registry_entry(self) -> None:
        self.create_output_bundle("kept_baseline")
        run = self.service.list_runs()[0]

        deleted = self.service.delete_run_output(run["run_id"])

        self.assertTrue(deleted["deleted"])
        self.assertFalse(Path(run["output_dir"]).exists())
        self.assertEqual([], self.service.list_runs())

    def test_ai_recommend_camera_objective_returns_follow_cam_patch(self) -> None:
        self.create_output_bundle("kept_baseline")
        run = self.service.list_runs()[0]

        recommendation = self.service.ai_recommend(
            run_id=run["run_id"],
            objective="Keep the camera steadier during fast pan and zoom moments",
        )

        self.assertEqual("Follow-Cam Stabilization", recommendation["title"])
        self.assertIn("follow_cam", recommendation["patch"])
        self.assertTrue(any(line.startswith("follow_cam.") for line in recommendation["patch_preview"]))
        self.assertTrue(recommendation["output_name_suggestion"].startswith("default_"))

    def test_ai_explain_language_zh_returns_chinese_summary(self) -> None:
        self.create_output_bundle("kept_baseline")
        run = self.service.list_runs()[0]

        explanation = self.service.ai_explain(
            run_id=run["run_id"],
            config_name=run["config_name"],
            focus="\u7a33\u5b9a\u955c\u5934",
            language="zh",
        )

        self.assertIn("\u8fd0\u884c", explanation["summary"])
        self.assertIn("\u5f53\u524d\u76ee\u6807", explanation["summary"])
        self.assertTrue(any("\u8fd0\u884c\u72b6\u6001" in item for item in explanation["evidence"]))

    def test_ai_recommend_language_zh_returns_chinese_copy(self) -> None:
        self.create_output_bundle("kept_baseline")
        run = self.service.list_runs()[0]

        recommendation = self.service.ai_recommend(
            run_id=run["run_id"],
            objective="\u8ba9\u955c\u5934\u66f4\u7a33\u4e00\u4e9b",
            language="zh",
        )

        self.assertEqual("\u8ddf\u968f\u955c\u5934\u7a33\u5b9a\u5316", recommendation["title"])
        self.assertIn("\u5e73\u79fb", recommendation["recommendation"])
        self.assertTrue(any("\u8ddf\u968f\u955c\u5934" in item for item in recommendation["evidence"]))

    def test_ai_improve_writes_report_and_updates_run_artifacts(self) -> None:
        output_dir = self.create_output_bundle("improve_baseline")
        self.write_json(
            "outputs/improve_baseline/ball_audit.json",
            {
                "schema_version": "1.0",
                "summary": {
                    "frame_count": 30,
                    "source_count": 1,
                    "tracklet_count": 1,
                    "suspicious_tracklet_count": 0,
                    "review_event_count": 1,
                    "lost_gap_count": 1,
                },
                "sources": [],
                "tracklets": [],
                "review_events": [
                    {
                        "source": "cleaned",
                        "type": "lost_gap",
                        "severity": "fail",
                        "start_frame": 10,
                        "end_frame": 20,
                        "frame_count": 11,
                        "reason": "Ball track is lost between tracklets.",
                    }
                ],
            },
        )
        run = self.service.list_runs()[0]

        response = self.service.ai_improve(
            run_id=run["run_id"],
            objective="recover the missing ball",
            model="gpt-improve",
            dry_run=True,
            max_items=1,
            language="en",
        )

        refreshed = self.service.get_run(run["run_id"])
        artifact_names = {artifact["name"] for artifact in refreshed["artifacts"]}
        self.assertEqual("ai_improvement_report.json", response["artifact_name"])
        self.assertEqual(str((output_dir / "ai_improvement_report.json").resolve()), response["artifact_path"])
        self.assertEqual("needs_rerun", response["summary"]["status"])
        self.assertEqual("rerun_ball_window", response["improvements"][0]["recommended_action"])
        self.assertEqual("targeted_rerun", response["improvements"][0]["legacy_recommended_action"])
        self.assertIn("ai_improvement_report.json", artifact_names)
        self.assertIn("metrics_report.json", artifact_names)
        self.assertEqual("needs_rerun", refreshed["stats"]["ai_improvement"]["status"])
        metrics_report = json.loads((output_dir / "metrics_report.json").read_text(encoding="utf-8"))
        self.assertEqual("needs_rerun", metrics_report["ai_improvement"]["status"])

    def test_ai_improve_route_writes_report(self) -> None:
        self.create_output_bundle("improve_route_baseline")
        run = self.service.list_runs()[0]

        response = improve_route(
            AIImproveRequest(run_id=run["run_id"], dry_run=True, max_items=1),
            service=self.service,
        )

        self.assertEqual("ai_improvement_report.json", response.artifact_name)
        self.assertTrue(Path(response.artifact_path).exists())

    def test_ai_improve_preserves_tracks_and_does_not_create_apply_artifacts(self) -> None:
        output_dir = self.create_output_bundle("improve_only_baseline")
        run = self.service.list_runs()[0]
        raw_path = output_dir / "ball_track.csv"
        cleaned_path = output_dir / "ball_track.cleaned.csv"
        before = {
            raw_path.name: self.file_fingerprint(raw_path),
            cleaned_path.name: self.file_fingerprint(cleaned_path),
        }

        response = self.service.ai_improve(
            run_id=run["run_id"],
            dry_run=True,
            max_items=1,
            language="en",
        )

        after = {
            raw_path.name: self.file_fingerprint(raw_path),
            cleaned_path.name: self.file_fingerprint(cleaned_path),
        }
        refreshed = self.service.get_run(run["run_id"])
        artifact_names = {artifact["name"] for artifact in refreshed["artifacts"]}

        self.assertEqual(before, after)
        self.assertEqual("ai_improvement_report.json", response["artifact_name"])
        self.assertIn("ai_improvement_report.json", artifact_names)
        self.assertNotIn("ai_improvement_approved_config_patch.json", artifact_names)
        self.assertNotIn("follow_cam_rerender_plan.json", artifact_names)
        self.assertNotIn("highlight_report.json", artifact_names)
        self.assertFalse((output_dir / "highlight.mp4").exists())

    def test_ai_improve_route_preserves_camera_summary_and_item_fields(self) -> None:
        output_dir = self.create_output_bundle("improve_camera_route_baseline")
        self.write_json(
            "outputs/improve_camera_route_baseline/camera_motion_audit.json",
            {
                "schema_version": "1.0",
                "summary": {"status": "ok", "review_event_count": 1},
                "review_events": [
                    {
                        "type": "camera_motion_spike",
                        "severity": "warn",
                        "start_frame": 40,
                        "end_frame": 40,
                        "reason": "Camera step exceeded warning threshold.",
                        "evidence": {"max_step_px": 120.0},
                    }
                ],
            },
        )
        (output_dir / "ball_track.csv").write_text(
            "Frame,Status,X,Y\n"
            "28,Detected,100,100\n"
            "36,Detected,102,100\n"
            "40,Detected,105,100\n"
            "44,Detected,108,100\n"
            "52,Detected,110,100\n",
            encoding="utf-8",
        )
        run = self.service.list_runs()[0]

        response = improve_route(
            AIImproveRequest(run_id=run["run_id"], dry_run=True, max_items=1),
            service=self.service,
        )

        self.assertEqual(1, response.summary.camera_improvement_count)
        self.assertEqual({"warn": 1}, response.summary.camera_severity_counts)
        self.assertEqual({"adjust_follow_cam": 1}, response.summary.camera_action_counts)
        self.assertEqual("cam_event_001", response.improvements[0].camera_motion_event_id)
        self.assertEqual("warn", response.improvements[0].camera_motion_severity)
        self.assertEqual(
            "stable_detected", response.improvements[0].evidence_payload["nearby_ball_track"]["classification"]
        )

    def test_ai_improvement_approve_writes_approved_actions(self) -> None:
        output_dir = self.create_output_bundle("approve_baseline")
        self.write_json(
            "outputs/approve_baseline/review_packets.json",
            {
                "summary": {"packet_count": 1},
                "packets": [
                    {
                        "packet_id": "packet_001",
                        "source": {"kind": "trigger", "type": "lost_gap", "start_frame": 10, "end_frame": 20},
                        "window": {"start_frame": 0, "end_frame": 35},
                    }
                ],
            },
        )
        self.write_json(
            "outputs/approve_baseline/ai_improvement_report.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-06-22T00:00:00+00:00",
                "model": "gpt-improve",
                "summary": {"status": "needs_rerun"},
                "improvements": [
                    {
                        "id": "imp_001",
                        "candidate_id": "candidate_001",
                        "priority": "P0",
                        "area": "tracking",
                        "failure_tags": ["ball_lost"],
                        "root_cause_module": "reacquisition",
                        "diagnosis": "Recover localized ball.",
                        "recommended_action": "targeted_rerun",
                        "rerun_scope": {"start_frame": 10, "end_frame": 20},
                        "local_search_roi": {
                            "coordinate_space": "image",
                            "frame": 15,
                            "x": 120,
                            "y": 40,
                            "width": 80,
                            "height": 50,
                            "confidence": 0.72,
                        },
                        "evidence_payload": {"source_packet_id": "packet_001"},
                        "confidence": 0.82,
                    }
                ],
            },
        )
        run = self.service.list_runs()[0]

        response = self.service.ai_improvement_approve(
            run_id=run["run_id"],
            improvement_ids=["imp_001"],
            approved_by="operator-a",
        )

        refreshed = self.service.get_run(run["run_id"])
        artifact_names = {artifact["name"] for artifact in refreshed["artifacts"]}
        written = json.loads((output_dir / "ai_improvement_approved_actions.json").read_text(encoding="utf-8"))
        self.assertEqual("ai_improvement_approved_actions.json", response["artifact_name"])
        self.assertEqual(response["approved_actions"], written["approved_actions"])
        self.assertEqual("rerun_ball_window", response["approved_actions"][0]["approved_action"])
        self.assertEqual(1, response["summary"]["approved_action_count"])
        self.assertEqual({"rerun_ball_window": 1}, response["summary"]["approved_action_counts"])
        self.assertTrue(response["summary"]["requires_execution"])
        self.assertTrue(response["summary"]["requires_high_recall_rerun"])
        self.assertFalse(response["summary"]["requires_tracking_rerun"])
        self.assertEqual(
            "ai_improvement_approved_actions.json", response["summary"]["artifacts"]["approved_actions"]["name"]
        )
        self.assertIn("ai_improvement_approved_actions.json", artifact_names)

    def test_ai_improvement_approve_route_validates_config_patch_overrides(self) -> None:
        output_dir = self.create_output_bundle("approve_route_baseline")
        self.write_json(
            "outputs/approve_route_baseline/review_packets.json",
            {
                "summary": {"packet_count": 1},
                "packets": [
                    {
                        "packet_id": "packet_001",
                        "source": {
                            "kind": "trigger",
                            "type": "candidate_ambiguity",
                            "start_frame": 40,
                            "end_frame": 52,
                        },
                        "window": {"start_frame": 40, "end_frame": 52},
                    }
                ],
            },
        )
        self.write_json(
            "outputs/approve_route_baseline/ai_improvement_report.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-06-22T00:00:00+00:00",
                "model": "gpt-improve",
                "summary": {"status": "needs_rerun"},
                "improvements": [
                    {
                        "id": "imp_filter",
                        "candidate_id": "noise_candidate_001",
                        "priority": "P1",
                        "area": "tracking",
                        "failure_tags": ["foot_confusion"],
                        "root_cause_module": "selection",
                        "start_frame": 40,
                        "end_frame": 52,
                        "diagnosis": "Noise filter can tighten.",
                        "recommended_action": "noise_filter_adjustment",
                        "source_packet_id": "packet_001",
                        "evidence": [{"source_packet_id": "packet_001"}],
                        "false_positive_class": "foot_confusion",
                        "config_patch": {"selection": {"min_accept_score": 0.55}},
                        "confidence": 0.7,
                    }
                ],
            },
        )
        run = self.service.list_runs()[0]

        response = approve_improvements_route(
            run["run_id"],
            AIImproveApprovalRequest(
                improvement_ids=["imp_filter"],
                config_patch_overrides={
                    "imp_filter": {
                        "selection": {"min_accept_score": 0.6},
                        "detector": {"confidence_threshold": 0.01},
                    }
                },
            ),
            service=self.service,
        )

        self.assertEqual({"selection": {"min_accept_score": 0.6}}, response.approved_actions[0].config_patch)
        self.assertEqual("foot_confusion", response.approved_actions[0].false_positive_class)
        self.assertEqual(1, response.summary.approved_action_count)
        self.assertEqual({"noise_filter_adjustment": 1}, response.summary.approved_action_counts)
        self.assertEqual("ai_improvement_approved_config_patch.json", response.summary.artifacts["config_patch"].name)
        self.assertTrue((output_dir / "ai_improvement_approved_config_patch.json").exists())
        self.assertTrue(any("detector.confidence_threshold" in warning for warning in response.warnings))

    def test_ai_improvement_approve_exposes_follow_cam_rerender_plan_artifact(self) -> None:
        output_dir = self.create_output_bundle("approve_follow_cam_baseline")
        self.write_json(
            "outputs/approve_follow_cam_baseline/ai_improvement_report.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-06-22T00:00:00+00:00",
                "model": "gpt-improve",
                "summary": {"status": "needs_rerun"},
                "improvements": [
                    {
                        "id": "imp_camera",
                        "candidate_id": "follow_cam_candidate_001",
                        "priority": "P1",
                        "area": "camera_motion",
                        "failure_tags": ["camera_catchup_spike"],
                        "root_cause_module": "follow_cam",
                        "camera_motion_event_id": "cam_event_001",
                        "start_frame": 40,
                        "end_frame": 40,
                        "diagnosis": "Stable tracking but follow-cam jumped.",
                        "recommended_action": "adjust_follow_cam",
                        "config_patch": {"follow_cam": {"glide_pan_smoothing": 0.2}},
                        "confidence": 0.74,
                    }
                ],
            },
        )
        run = self.service.list_runs()[0]

        response = self.service.ai_improvement_approve(
            run_id=run["run_id"],
            improvement_ids=["imp_camera"],
            approved_by="operator-a",
        )

        refreshed = self.service.get_run(run["run_id"])
        artifact_names = {artifact["name"] for artifact in refreshed["artifacts"]}
        plan = json.loads((output_dir / "follow_cam_rerender_plan.json").read_text(encoding="utf-8"))
        self.assertEqual("follow_cam_rerender_plan.json", response["follow_cam_rerender_plan_artifact_name"])
        self.assertEqual(
            str((output_dir / "follow_cam_rerender_plan.json").resolve()),
            response["follow_cam_rerender_plan_artifact_path"],
        )
        self.assertIn("follow_cam_rerender_plan.json", artifact_names)
        self.assertFalse(plan["requires_tracking_rerun"])
        self.assertEqual({"follow_cam": {"glide_pan_smoothing": 0.2}}, plan["recommended_config_patch"])

    def test_ai_improvement_approve_tracking_rerun_plan_is_not_follow_cam_only(self) -> None:
        output_dir = self.create_output_bundle("approve_tracking_rerun_baseline")
        self.write_json(
            "outputs/approve_tracking_rerun_baseline/ai_improvement_report.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-06-22T00:00:00+00:00",
                "model": "gpt-improve",
                "summary": {"status": "needs_rerun"},
                "improvements": [
                    {
                        "id": "imp_camera_track",
                        "candidate_id": "follow_cam_candidate_track_001",
                        "priority": "P0",
                        "area": "camera_motion",
                        "failure_tags": ["camera_catchup_spike", "ball_lost"],
                        "root_cause_module": "follow_cam",
                        "camera_motion_event_id": "cam_event_001",
                        "start_frame": 40,
                        "end_frame": 42,
                        "diagnosis": "Camera jump is track-driven.",
                        "recommended_action": "tracking_rerun_before_follow_cam",
                        "rerun_scope": {"start_frame": 28, "end_frame": 54},
                        "confidence": 0.8,
                    }
                ],
            },
        )
        run = self.service.list_runs()[0]

        response = self.service.ai_improvement_approve(
            run_id=run["run_id"],
            improvement_ids=["imp_camera_track"],
            approved_by="operator-a",
        )

        plan = json.loads((output_dir / "follow_cam_rerender_plan.json").read_text(encoding="utf-8"))
        self.assertTrue(plan["requires_tracking_rerun"])
        self.assertEqual({"start_frame": 28, "end_frame": 54}, plan["tracking_rerun_scope"])
        self.assertTrue(response["summary"]["requires_tracking_rerun"])
        self.assertFalse(response["summary"]["requires_follow_cam_rerender"])
        self.assertEqual("tracking_rerun_before_follow_cam", response["approved_actions"][0]["approved_action"])

    def test_ai_improvement_approve_clears_stale_config_patch_artifact_from_response(self) -> None:
        output_dir = self.create_output_bundle("approve_no_patch_baseline")
        self.write_json(
            "outputs/approve_no_patch_baseline/ai_improvement_approved_config_patch.json",
            {"schema_version": "1.0", "merged_config_patch": {"selection": {"min_accept_score": 0.99}}},
        )
        self.write_json(
            "outputs/approve_no_patch_baseline/ai_improvement_report.json",
            {
                "schema_version": "1.0",
                "generated_at": "2026-06-22T00:00:00+00:00",
                "model": "gpt-improve",
                "summary": {"status": "needs_rerun"},
                "improvements": [
                    {
                        "id": "imp_manual",
                        "priority": "P2",
                        "area": "tracking",
                        "failure_tags": ["unknown"],
                        "root_cause_module": "unknown",
                        "diagnosis": "Manual inspection only.",
                        "recommended_action": "manual_review",
                        "confidence": 0.5,
                    }
                ],
            },
        )
        run = self.service.list_runs()[0]

        response = self.service.ai_improvement_approve(
            run["run_id"],
            improvement_ids=["imp_manual"],
            approved_by="operator-a",
        )

        self.assertIsNone(response["config_patch_artifact_name"])
        self.assertIsNone(response["config_patch_artifact_path"])
        self.assertFalse((output_dir / "ai_improvement_approved_config_patch.json").exists())

    def test_ai_frame_window_requires_ordered_frames(self) -> None:
        with self.assertRaises(ValidationError):
            AIFrameWindow(start_frame=30, end_frame=10)

    def test_create_app_registers_expected_routes(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        route_paths = {route.path for route in app.routes}

        expected_paths = {
            "/api/v1/health",
            "/api/v1/inputs",
            "/api/v1/inputs/field-preview",
            "/api/v1/inputs/field-suggestion",
            "/api/v1/inputs/quality-check",
            "/api/v1/configs",
            "/api/v1/configs/{name:path}",
            "/api/v1/runs",
            "/api/v1/runs/asset-groups",
            "/api/v1/runs/{run_id}",
            "/api/v1/runs/{run_id}/follow-cam-render",
            "/api/v1/runs/{run_id}/highlight-render",
            "/api/v1/runs/{run_id}/ai-improvement-status",
            "/api/v1/runs/{run_id}/artifacts",
            "/api/v1/runs/{run_id}/artifacts/{artifact_name:path}",
            "/api/v1/runs/{run_id}/cleanup-report",
            "/api/v1/runs/{run_id}/follow-cam-report",
            "/api/v1/runs/{run_id}/ball-audit",
            "/api/v1/runs/{run_id}/ai-review-triggers",
            "/api/v1/runs/{run_id}/event-candidates",
            "/api/v1/runs/{run_id}/player-tracks",
            "/api/v1/runs/{run_id}/camera-path",
            "/api/v1/ai/explain",
            "/api/v1/ai/recommend",
            "/api/v1/ai/improve",
            "/api/v1/ai/improve/{run_id}/approve",
            "/api/v1/ai/config-diff",
        }

        self.assertTrue(expected_paths.issubset(route_paths))

    def test_create_app_documents_quality_check_domain_errors(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        operation = app.openapi()["paths"]["/api/v1/inputs/quality-check"]["post"]

        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["400"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["404"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/HTTPValidationError",
            operation["responses"]["422"]["content"]["application/json"]["schema"]["$ref"],
        )

    def test_create_app_documents_ball_audit_response_schema(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        operation = app.openapi()["paths"]["/api/v1/runs/{run_id}/ball-audit"]["get"]

        self.assertEqual(
            "#/components/schemas/BallAuditReport",
            operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["404"]["content"]["application/json"]["schema"]["$ref"],
        )

    def test_create_app_documents_ai_review_triggers_response_schema(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        operation = app.openapi()["paths"]["/api/v1/runs/{run_id}/ai-review-triggers"]["get"]

        self.assertEqual(
            "#/components/schemas/AIReviewTriggerReport",
            operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["404"]["content"]["application/json"]["schema"]["$ref"],
        )

    def test_create_app_documents_player_tracks_response_schema(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        operation = app.openapi()["paths"]["/api/v1/runs/{run_id}/player-tracks"]["get"]

        self.assertEqual(
            "#/components/schemas/PlayerTracksReport",
            operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["404"]["content"]["application/json"]["schema"]["$ref"],
        )

    def test_create_app_documents_event_candidates_response_schema(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        openapi = app.openapi()
        operation = openapi["paths"]["/api/v1/runs/{run_id}/event-candidates"]["get"]

        self.assertEqual(
            "#/components/schemas/EventCandidateReport",
            operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["404"]["content"]["application/json"]["schema"]["$ref"],
        )
        report_schema = openapi["components"]["schemas"]["EventCandidateReport"]
        self.assertIn("warnings", report_schema["properties"])
        self.assertEqual("array", report_schema["properties"]["warnings"]["type"])
        candidate_schema = openapi["components"]["schemas"]["EventCandidate"]
        self.assertIn("core_window", candidate_schema["required"])
        self.assertIn("buffer_policy", candidate_schema["required"])
        self.assertEqual(
            "#/components/schemas/EventCandidateBufferPolicy",
            candidate_schema["properties"]["buffer_policy"]["$ref"],
        )
        buffer_schema = openapi["components"]["schemas"]["EventCandidateBufferPolicy"]
        self.assertIn("fps_source", buffer_schema["required"])
        self.assertIn("min_tail_frames", buffer_schema["required"])

    def test_create_app_documents_highlight_render_request_schema(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        openapi = app.openapi()
        operation = openapi["paths"]["/api/v1/runs/{run_id}/highlight-render"]["post"]

        self.assertEqual(
            "#/components/schemas/HighlightRenderRequest",
            operation["requestBody"]["content"]["application/json"]["schema"]["$ref"],
        )
        request_schema = openapi["components"]["schemas"]["HighlightRenderRequest"]
        self.assertIn("oneOf", request_schema)
        self.assertEqual(3, len(request_schema["oneOf"]))
        self.assertEqual(
            "#/components/schemas/RunRecord",
            operation["responses"]["202"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["404"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["409"]["content"]["application/json"]["schema"]["$ref"],
        )

    def test_create_app_documents_ai_improvement_status_response_schema(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        operation = app.openapi()["paths"]["/api/v1/runs/{run_id}/ai-improvement-status"]["get"]

        self.assertEqual(
            "#/components/schemas/AIImprovementStatusResponse",
            operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["404"]["content"]["application/json"]["schema"]["$ref"],
        )
        response_schema = app.openapi()["components"]["schemas"]["AIImprovementStatusResponse"]
        self.assertIn("items_by_problem_type", response_schema["required"])
        self.assertIn("final_selected_artifacts", response_schema["required"])

    def test_create_app_documents_ai_improve_schema(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        operation = app.openapi()["paths"]["/api/v1/ai/improve"]["post"]

        self.assertEqual(
            "#/components/schemas/AIImproveRequest",
            operation["requestBody"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/AIImproveResponse",
            operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
        )

    def test_create_app_documents_ai_improve_approval_schema(self) -> None:
        app = create_app(self.repo_root, initialize_service=False)
        operation = app.openapi()["paths"]["/api/v1/ai/improve/{run_id}/approve"]["post"]

        self.assertEqual(
            "#/components/schemas/AIImproveApprovalRequest",
            operation["requestBody"]["content"]["application/json"]["schema"]["$ref"],
        )
        self.assertEqual(
            "#/components/schemas/AIImproveApprovalResponse",
            operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
        )


if __name__ == "__main__":
    unittest.main()
