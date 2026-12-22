"""Run with python -I tests/test_rodin.py. No server, keyring or network needed."""
import io
import json
import os
import runpy
import shutil
import struct
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch
from uuid import UUID

import numpy as np
import requests
from PIL import Image

# Import Pillow above so its plugin registry survives restoring sys.modules.
# Load the Gallery and cloud node without starting the ComfyUI registry.
root = Path(__file__).resolve().parents[1]
package = ModuleType("cloud_nodes")
package.__path__ = [str(root / "nodes")]
folders = ModuleType("folder_paths")
with patch.dict(sys.modules, {"cloud_nodes": package, "folder_paths": folders, "keyring": None}):
    from cloud_nodes import keystore, rodin_api
    from cloud_nodes.gallery_approval_node import GalleryApprovalNode, batch_signature
    from cloud_nodes.engine_check_node import filter_deliverable_assets
    from cloud_nodes.unified_3d_node import Unified3DGeneratorNode


def response(data, status=201):
    result = requests.Response()
    result.status_code = status
    result._content = data if isinstance(data, bytes) else json.dumps(data).encode()
    result._content_consumed = True
    return result


TASK = "123e4567-e89b-12d3-a456-426614174000"


def status(*pairs):
    return response({"jobs": [{"uuid": uid, "status": state} for uid, state in pairs]})


def success():
    return [
        response({"uuid": TASK, "jobs": {"subscription_key": "sub", "uuids": ["a", "b"]}}),
        status(("b", "Done"), ("a", "Done")),
        response({"list": [{"name": "preview.png"}, {"name": "model.GLB",
                           "url": "https://storage.example/model?signature=temporary"}]}),
        response(struct.pack("<4sII", b"glTF", 2, 4096) + bytes(4084), 200),
    ]


class RodinTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        folders.get_output_directory = folders.get_temp_directory = lambda: tmp.name
        self.image = self.root / "geekatplay_gallery" / "concept_1_abcd_001.png"
        self.image.parent.mkdir()
        self.image.write_bytes(b"synthetic-image")
        self.asset = {"id": "a", "name": "Jar", "image_path": str(self.image)}
        self.node = Unified3DGeneratorNode()
        self.log = io.StringIO()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(keystore, "FALLBACK_PATH", str(self.root / "keys")))
        stack.enter_context(redirect_stdout(self.log))
        self.send = self.mock(requests.Session, "send")
        self.sleep = self.mock(rodin_api.time, "sleep")
        self.save = self.mock(keystore, "save_key")

    def mock(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def generate(self, **options):
        args = dict(engine="rodin", output_format="GLB", dry_run_mock=False,
                    rodin_upload=rodin_api.TRIAL)
        args.update(options)
        result = self.node.generate_3d_assets(json.dumps([self.asset]), **args)
        self.save.assert_not_called()
        return json.loads(result["result"][0])[0]

    def test_trial_and_request_sequence(self):
        limited = response({}, 429)
        limited.headers["Retry-After"] = "23"
        mixed = status(("a", "Done"), ("b", "Waiting"))
        replies = success()
        self.send.side_effect = replies[:1] + [limited, mixed] + replies[1:]
        item = self.generate()
        self.assertEqual(item["generation_status"], "LIVE_SUCCESS")
        self.assertEqual(filter_deliverable_assets([item])[0], [item])
        self.assertEqual(Path(item["model_path"]).stat().st_size, 4096)
        calls = self.send.call_args_list
        reqs = [c.args[0] for c in calls]
        self.assertEqual([r.url for r in reqs[:-1]], [
            rodin_api.BASE + "/" + part for part in ("rodin", "status", "status", "status", "download")])
        self.assertTrue(all(c.kwargs["allow_redirects"] is False for c in calls))
        self.assertTrue(all(r.headers["Authorization"] == "Bearer vibecoding" for r in reqs[:-1]))
        self.assertNotIn("Authorization", reqs[-1].headers)
        self.assertEqual(reqs[-1].method, "GET")
        self.assertEqual(json.loads(reqs[1].body), {"subscription_key": "sub"})
        self.assertEqual(json.loads(reqs[-2].body), {"task_uuid": TASK})
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [5, 23, 30])
        for token in [b'name="images"', b"synthetic-image", b"Gen-2.5-Low", b"glb", b"Quad", b"15000", b"PBR"]:
            self.assertIn(token, reqs[0].body)
        self.assertNotIn(str(self.image).encode(), reqs[0].body)
        self.assertNotIn("signature", str(item))

    def test_whitespace_uses_trial(self):
        os.environ["HYPER3D_API_KEY"] = " \t"
        self.send.side_effect = success()
        self.assertEqual(self.generate()["generation_status"], "LIVE_SUCCESS")
        self.assertEqual(self.send.call_args_list[0].args[0].headers["Authorization"], "Bearer vibecoding")

    def test_personal_vault_precedence_and_material(self):
        os.environ["HYPER3D_API_KEY"] = "other"
        self.mock(keystore, "_HAVE_KEYRING", new=True)
        vault = self.mock(keystore, "keyring", new=Mock())
        vault.get_password.return_value = " fake-personal "
        self.asset["include_texture"] = False
        self.send.side_effect = success()
        item = self.generate(rodin_upload=rodin_api.PERSONAL, default_topology="triangle")
        vault.get_password.assert_called_once_with(keystore.KEYRING_SERVICE, "HYPER3D_API_KEY")
        self.assertEqual(item["generation_status"], "LIVE_SUCCESS")
        for call in self.send.call_args_list[:-1]:
            self.assertEqual(call.args[0].headers["Authorization"], "Bearer fake-personal")
        body = self.send.call_args_list[0].args[0].body
        self.assertIn(b"Raw", body)
        self.assertIn(b"None", body)
        self.assertNotIn(b"fake-personal", body)
        self.assertNotIn("fake-personal", str(item) + self.log.getvalue())
        self.assertNotIn("Authorization", self.send.call_args.args[0].headers)

    def test_consent_must_match_key(self):
        for key, mode in [("", "Off"), ("", rodin_api.PERSONAL), ("fake", rodin_api.TRIAL)]:
            os.environ["HYPER3D_API_KEY"] = key
            with self.assertRaisesRegex(ValueError, "no images uploaded"):
                self.generate(rodin_upload=mode)
        self.send.assert_not_called()

    def test_trial_failure_no_resubmit(self):
        for reply in [response({}, 429), response({"error": "REJECTED"}), response({}, 307)]:
            self.send.reset_mock()
            self.send.return_value = reply
            item = self.generate()
            self.assertIn("HYPER3D_API_KEY", item["generation_status"])
            self.send.assert_called_once()
            self.assertFalse(item["model_path"])

    def test_personal_failure_no_fallback_or_leak(self):
        os.environ["HYPER3D_API_KEY"] = "fake-personal"
        self.send.side_effect = requests.ConnectionError("secret: fake-personal")
        item = self.generate(rodin_upload=rodin_api.PERSONAL)
        self.assertIn("Personal key", item["generation_status"])
        self.send.assert_called_once()
        self.assertNotIn("fake-personal", str(item) + self.log.getvalue())

    def test_batch_pins_one_key_even_after_rejection(self):
        lookup = self.mock(keystore, "get_key", side_effect=["fake-personal", ""])
        self.send.side_effect = [response({}, 401)] + success()
        result = self.node.generate_3d_assets(
            json.dumps([self.asset, dict(self.asset, id="b")]), engine="rodin",
            output_format="GLB", dry_run_mock=False, rodin_upload=rodin_api.PERSONAL)
        lookup.assert_called_once_with("rodin")
        first, second = json.loads(result["result"][0])
        self.assertIn("Personal key", first["generation_status"])
        self.assertEqual(second["generation_status"], "LIVE_SUCCESS")
        self.assertEqual(self.send.call_count, 5)
        for call in self.send.call_args_list[:-1]:
            self.assertEqual(call.args[0].headers["Authorization"], "Bearer fake-personal")

    def test_poll_retry_after_beyond_deadline(self):
        limited = response({}, 429)
        limited.headers["Retry-After"] = "1201"
        self.send.side_effect = [success()[0], limited]
        self.assertIn("timed out", self.generate()["generation_status"])
        self.sleep.assert_called_once_with(5)
        self.assertEqual(self.send.call_count, 2)

    def test_failed_job_stops_before_download(self):
        self.send.side_effect = [success()[0], status(("b", "Failed"))]
        self.assertIn("generation failed", self.generate()["generation_status"])
        self.assertEqual(self.send.call_count, 2)

    def test_invalid_download_never_delivers_stale_mesh(self):
        self.send.side_effect = success()
        dest = Path(self.generate()["model_path"])
        self.asset["source_file"] = str(dest)
        for tail in [[response({"list": [{"name": "x.glb", "url": "http://storage.example"}]})],
                     [response({"list": []}) for _ in range(3)], [success()[2], response(b"truncated", 200)]]:
            self.send.side_effect = success()[:2] + tail
            item = self.generate()
            self.assertFalse(filter_deliverable_assets([item])[0])
            self.assertEqual(dest.stat().st_size, 4096)
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_default_provider_and_mock_do_not_use_rodin(self):
        lookup = self.mock(keystore, "get_key", return_value="")
        self.assertEqual(self.node.INPUT_TYPES()["required"]["engine"][1]["default"], "tripo")
        self.node.generate_3d_assets(json.dumps([self.asset]), dry_run_mock=False)
        self.assertEqual(self.generate(dry_run_mock=True)["generation_status"], "MOCK_SUCCESS")
        self.assertNotIn("rodin", [c.args[0] for c in lookup.call_args_list])
        self.send.assert_not_called()

    def test_single_preview_cannot_approve_another_batch(self):
        class Images:
            def __init__(self, arr):
                self.arr = arr
                self.shape = arr.shape

            def __getitem__(self, index):
                return Images(self.arr[index])

            def detach(self):
                return self

            def cpu(self):
                return self

            def numpy(self):
                return self.arr

        images = Images(np.zeros((2, 8, 8, 3), dtype=np.float32))
        assets = [{"id": "a"}, {"id": "b"}]
        sig = batch_signature(images, assets)
        single = {"__batch__": sig, "__rodin_single__": "a", "a": {"approved": True}}

        def approve(selection, items=assets):
            result = GalleryApprovalNode().process_approval(
                images, json.dumps(items), "Approve All (Auto)", json.dumps(selection))
            return result["result"]

        for selection, items in [(dict(single, __batch__="old"), assets),
                                 (dict(single, b={"approved": True}), assets),
                                 (single, [{"id": "b"}, {"id": "c"}]),
                                 (single, [{"id": "a"}, {"id": "a"}])]:
            self.assertEqual(approve(selection, items)[2], 0)
        self.assertEqual(approve({})[2], 2)
        manifest, _, count = approve(single)
        self.assertEqual(count, 1)
        selected = json.loads(manifest)[0]
        self.assertEqual(selected["id"], "a")
        with Image.open(selected["image_path"]) as png:
            self.assertEqual(png.format, "PNG")
            png.verify()
        self.send.side_effect = success()
        self.node.generate_3d_assets(manifest, engine="rodin", output_format="GLB",
                                     dry_run_mock=False, rodin_upload=rodin_api.TRIAL)
        self.assertEqual(self.send.call_count, 4)

    def test_status_requires_all_submitted_jobs(self):
        replies = success()
        self.send.side_effect = [
            replies[0], status(), status(("a", "Done")), status(("a", "Done"), ("a", "Done")),
            status(("a", "Done"), ("other", "Done")), *replies[1:]]
        self.assertEqual(self.generate()["generation_status"], "LIVE_SUCCESS")
        self.assertEqual([c.args[0].url.rsplit("/", 1)[-1] for c in self.send.call_args_list[:-1]],
                         ["rodin"] + ["status"] * 5 + ["download"])

    def test_missing_job_ids_cannot_download(self):
        self.send.return_value = response({"uuid": TASK, "jobs": {"subscription_key": "sub", "uuids": []}})
        self.assertFalse(self.generate()["model_path"])
        self.send.assert_called_once()

    def test_download_refreshes_link_without_new_generation(self):
        os.environ["HYPER3D_API_KEY"] = "fake-personal"
        limited = response({}, 429)
        limited.headers["Retry-After"] = "21"
        stale = response({"list": [{"name": "file.glb", "url": "https://storage.example/expired"}]})
        replies = success()
        self.send.side_effect = replies[:2] + [limited, stale, response({}, 403)] + replies[2:]
        self.assertEqual(self.generate(rodin_upload=rodin_api.PERSONAL)["generation_status"], "LIVE_SUCCESS")
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [5, 21, 10])
        requests_sent = [c.args[0] for c in self.send.call_args_list]
        self.assertEqual([r.url.split("/")[-1] for r in requests_sent if r.method == "POST"],
                         ["rodin", "status", "download", "download", "download"])
        for req in requests_sent:
            if req.method == "GET":
                self.assertNotIn("Authorization", req.headers)
            else:
                self.assertEqual(req.headers["Authorization"], "Bearer fake-personal")

    def test_exhaustion_and_download_only_recovery(self):
        self.send.side_effect = success()[:2] + [response({}, 503) for _ in range(3)]
        item = self.generate()
        self.assertEqual(self.send.call_count, 5)
        self.assertIn("Do not resubmit", item["generation_status"])
        self.assertNotIn(TASK, str(item))
        self.assertIn("python nodes/rodin_api.py trial " + TASK, self.log.getvalue())
        self.send.reset_mock()
        self.send.side_effect = success()[2:]
        with patch.dict(sys.modules, {"keystore": keystore}), patch.object(Path, "cwd", return_value=self.root):
            with self.assertRaises(rodin_api.RodinError):
                rodin_api._recover("personal", UUID(TASK))
            self.send.assert_not_called()
            dest = rodin_api._recover("trial", UUID(TASK))
            self.assertTrue(dest.is_file())
            with self.assertRaises(rodin_api.RodinError):
                rodin_api._recover("trial", UUID(TASK))
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args_list[0].args[0].url, rodin_api.BASE + "/download")
        self.assertEqual(self.send.call_args_list[1].args[0].method, "GET")

    def test_recovery_command_with_isolated_python(self):
        # Exercise the entry point without consulting the machine vault or plugin config.
        nodes = self.root / "nodes"
        nodes.mkdir()
        for filename in ("keystore.py", "rodin_api.py"):
            shutil.copyfile(root / "nodes" / filename, nodes / filename)
        script = str(nodes / "rodin_api.py")
        self.send.side_effect = success()[2:]
        with patch.dict(sys.modules, {"keyring": None}), patch.object(sys, "path", sys.path.copy()), \
                patch.object(sys, "argv", [script, "trial", TASK]), patch.object(Path, "cwd", return_value=self.root):
            sys.modules.pop("keystore", None)
            runpy.run_path(script, run_name="__main__")
        self.assertEqual((self.root / f"rodin-{TASK}.glb").stat().st_size, 4096)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(json.loads(self.send.call_args_list[0].args[0].body), {"task_uuid": TASK})
        self.assertNotIn("Authorization", self.send.call_args.args[0].headers)

    def test_input_violation_does_not_suggest_changing_keys(self):
        self.send.return_value = response({"error": "IMAGE_CONTENT_VIOLATION", "message": "private detail"})
        msg = self.generate()["generation_status"]
        self.assertIn("content checks", msg)
        self.assertNotIn("HYPER3D_API_KEY", msg)
        self.assertNotIn("private detail", msg)
        self.send.assert_called_once()

    def test_collisions_block_the_entire_batch_before_upload(self):
        for first, second in [("A/B", "A B"), ("Jar", "jar"), ("X" * 101, "X" * 100 + "Y")]:
            items = [dict(self.asset, id="unique"), dict(self.asset, name=first), dict(self.asset, name=second)]
            with self.assertRaisesRegex(ValueError, "collide"):
                self.node.generate_3d_assets(json.dumps(items), engine="rodin", output_format="GLB",
                                             dry_run_mock=False, rodin_upload=rodin_api.TRIAL)
        self.send.assert_not_called()

    def test_unsupported_or_unapproved(self):
        with self.assertRaisesRegex(ValueError, "GLB"):
            self.generate(output_format="FBX")
        self.asset["include_rigging"] = True
        with self.assertRaisesRegex(ValueError, "Auto-Rig"):
            self.generate()
        self.asset["include_rigging"] = False
        other = self.root / "concept_other.png"
        other.write_bytes(b"unapproved")
        self.asset["image_path"] = str(other)
        self.assertIn("Gallery PNG", self.generate()["generation_status"])
        self.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
