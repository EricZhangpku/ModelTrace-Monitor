"""Exercise the shipped scorer offline with synthetic, non-research samples."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import engine
import install


class ReferenceBank(unittest.TestCase):
    def test_installed_bank_tracks_both_astra_versions(self):
        with tempfile.TemporaryDirectory() as folder:
            install.stage(Path(folder))
            for rel in (
                "data/unified_bank.json",
                "fingerprint.py",
                "v6_portable.py",
                "LICENSE",
            ):
                self.assertEqual(
                    (Path(folder) / "vendor" / rel).read_bytes(),
                    (engine.ROOT / "vendor" / rel).read_bytes(),
                )
            raw = (Path(folder) / "vendor/data/unified_bank.json").read_bytes()
        self.assertEqual(
            hashlib.sha256(raw).hexdigest(),
            "8d5484b9e67df606d9bf00e59525be43c03386760176a13c42d92d37f723334a",
        )
        ids = [m["id"] for m in json.loads(raw)["models"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue({"gpt-6.2-astra", "gpt-6.3-astra", "gpt-5.6-sol"}.issubset(ids))

    def test_astra_uses_real_scorer_without_extra_probes(self):
        # No model service. The same three answers must yield the same prediction
        # regardless of the label supplied by the operator.
        response = "\n".join(
            map(
                json.dumps,
                [
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": " ".join(map(str, range(1, 321))),
                        },
                    },
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 5, "output_tokens": 2},
                    },
                ],
            )
        )
        probe = engine.Probe("offline", "xhigh")
        scores = []
        for name in ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-unlisted-fixture"):
            stats = {}
            with (
                patch.object(engine, "docker", side_effect=AssertionError),
                patch.object(probe, "container", return_value=response) as ask,
            ):
                probe(name, "fingerprint", stats, lambda: False)
                self.assertEqual(ask.call_count, 3)
            self.assertEqual(len(stats["samples"]), 3)
            self.assertEqual(stats["modeltrace_commit"], engine.MODELTRACE_COMMIT)
            self.assertEqual(
                stats["bank_sha256"],
                hashlib.sha256(
                    (engine.ROOT / "vendor/data/unified_bank.json").read_bytes()
                ).hexdigest(),
            )
            self.assertEqual(
                set(stats["decision_checks"]), {"tau_abs", "dom_rival", "dom_u"}
            )
            self.assertEqual(
                all(stats["decision_checks"].values()), bool(stats["accepted"])
            )
            if name == "gpt-unlisted-fixture":
                self.assertEqual(stats["verdict"], "unlisted")
            else:
                verdict = (
                    "unknown"
                    if not stats["accepted"]
                    else "match"
                    if stats["accepted"] == name
                    else "mismatch"
                )
                self.assertEqual(stats["verdict"], verdict)
            scores.append((stats["top"], stats["accepted"], stats["probability"]))
        self.assertEqual(scores[0], scores[1])
        self.assertEqual(scores[1], scores[2])
