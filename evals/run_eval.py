import argparse
import asyncio
import sys
from pathlib import Path

from fx_stp_api.evaluator import (
    EvalQualityThresholds,
    evaluate_cases,
    load_golden_dataset,
    render_markdown_report,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ROVO offline evaluation & CI quality gates.")
    parser.add_argument(
        "--dataset",
        default="evals/golden_dataset.json",
        help="Path to golden benchmark JSON file.",
    )
    parser.add_argument(
        "--output",
        default="evals/latest_report.json",
        help="Path to write JSON evaluation artifact.",
    )
    parser.add_argument(
        "--markdown-output",
        default="evals/latest_report.md",
        help="Path to write Markdown evaluation scorecard.",
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="Enable optional LLM-as-a-Judge faithfulness & actionability scoring.",
    )
    parser.add_argument(
        "--max-p95-ms",
        type=float,
        default=35000.0,
        help="CI gate threshold for p95 latency in milliseconds.",
    )
    args = parser.parse_args()

    cases = load_golden_dataset(args.dataset)
    thresholds = EvalQualityThresholds(max_p95_latency_ms=args.max_p95_ms)

    report = asyncio.run(
        evaluate_cases(
            cases,
            run_judge=args.judge,
            thresholds=thresholds,
        )
    )

    md = render_markdown_report(report)
    print(md)

    out_json = Path(args.output)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    out_md = Path(args.markdown_output)
    out_md.write_text(md, encoding="utf-8")

    print(f"\nSaved JSON report -> {out_json}")
    print(f"Saved Markdown report -> {out_md}")
    return 0 if report.quality_gate_passed else 1


if __name__ == "__main__":
    sys.exit(main())