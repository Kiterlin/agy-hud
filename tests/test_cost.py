from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agy_hud.config import DEFAULT_CONFIG
from agy_hud.cost import CostEstimate, estimate_from_transcript, estimate_session_cost, format_cost
from agy_hud.render import render_hud
from agy_hud.width import strip_ansi


class TestCost(unittest.TestCase):
    def _write_jsonl(self, path: Path, rows: list[dict]) -> None:
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def test_format_cost(self) -> None:
        self.assertEqual(format_cost(None), "")
        self.assertEqual(format_cost(CostEstimate(usd=0.0, estimated=True)), "")
        self.assertEqual(format_cost(CostEstimate(usd=0.0042, estimated=True)), "~$0.004")
        self.assertEqual(format_cost(CostEstimate(usd=1.426, estimated=True)), "~$1.43")
        self.assertEqual(format_cost(CostEstimate(usd=2.5, estimated=False)), "$2.50")

    def test_native_payload_cost_preferred(self) -> None:
        est = estimate_session_cost({"cost": {"total_usd": 0.75, "estimated": False}})
        self.assertEqual(est, CostEstimate(usd=0.75, estimated=False))

        est_approx = estimate_session_cost({"cost": {"total_usd": 1.25, "estimated": True}})
        self.assertEqual(est_approx, CostEstimate(usd=1.25, estimated=True))

    def test_transcript_estimation_mixed_models_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "transcript.jsonl"
            cpath = Path(tmp) / ".agy-hud-cost.json"
            rows = [
                # Step 1 appears twice; only latest entry should count
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 500_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 1_000_000,   # $3.00
                    "cache_read_tokens": 2_000_000,  # $0.30
                    "output_tokens": 100_000,    # $1.50
                },
                # Step 2: checkpoint with fallback model (gemini-4-neon-medium -> same Neon rates)
                {
                    "step_index": 2,
                    "type": "CHECKPOINT",
                    "model": "",
                    "input_tokens": 100_000,     # $0.30
                    "cache_read_tokens": 0,
                    "output_tokens": 10_000,     # $0.15
                },
                # Step 3: different model (claude-sonnet-5-5 -> $2 in / $10 out / $0.10 cache)
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "model": "claude-sonnet-5-5",
                    "input_tokens": 500_000,     # $1.00
                    "cache_read_tokens": 1_000_000,  # $0.10
                    "output_tokens": 50_000,     # $0.50
                },
            ]
            self._write_jsonl(tpath, rows)

            usd = estimate_from_transcript(tpath, "gemini-4-neon-medium", cache_path=cpath)
            # 3.00 + 0.30 + 1.50 + 0.30 + 0.15 + 1.00 + 0.10 + 0.50 = 6.85
            self.assertAlmostEqual(usd, 6.85, places=6)
            self.assertTrue(cpath.is_file())

            # Cache hit returns identical result
            usd_cached = estimate_from_transcript(tpath, "gemini-4-neon-medium", cache_path=cpath)
            self.assertAlmostEqual(usd_cached, 6.85, places=6)

            # Appending a new step invalidates cache and increases total
            rows.append(
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-hydrogen",
                    "input_tokens": 1_000_000,   # $1.50
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                }
            )
            self._write_jsonl(tpath, rows)
            usd_updated = estimate_from_transcript(tpath, "gemini-4-neon-medium", cache_path=cpath)
            self.assertAlmostEqual(usd_updated, 8.35, places=6)

    def test_render_hud_cost_toggle_expanded_and_compact(self) -> None:
        payload = {
            "model": {"id": "Gemini 4 Neon (High)", "display_name": "Gemini 4 Neon (High)"},
            "workspace": {"current_dir": "/home/dev/app"},
            "context_window": {"used_percentage": 12.0, "context_window_size": 1048576},
            "quota": {"gemini-5h": {"remaining_fraction": 0.9, "reset_in_seconds": 3600}},
            "terminal_width": 140,
        }

        cfg_on = copy.deepcopy(DEFAULT_CONFIG)
        cfg_on["display"]["showCost"] = True
        lines_on = render_hud(
            payload,
            cfg_on,
            use_git_override=True,
            cost_override=CostEstimate(usd=2.34, estimated=True),
            use_cost_override=True,
        )
        self.assertIn("~$2.34", strip_ansi(lines_on[0]))

        cfg_off = copy.deepcopy(DEFAULT_CONFIG)
        cfg_off["display"]["showCost"] = False
        lines_off = render_hud(
            payload,
            cfg_off,
            use_git_override=True,
            cost_override=CostEstimate(usd=2.34, estimated=True),
            use_cost_override=True,
        )
        self.assertNotIn("~$2.34", "\n".join(strip_ansi(ln) for ln in lines_off))

        cfg_compact = copy.deepcopy(DEFAULT_CONFIG)
        cfg_compact["layout"] = "compact"
        cfg_compact["display"]["showCost"] = True
        lines_compact = render_hud(
            payload,
            cfg_compact,
            use_git_override=True,
            cost_override=CostEstimate(usd=2.34, estimated=True),
            use_cost_override=True,
        )
        self.assertIn("~$2.34", strip_ansi(lines_compact[0]))


if __name__ == "__main__":
    unittest.main()
