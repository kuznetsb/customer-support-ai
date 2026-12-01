import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

from tqdm import tqdm

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "app"))

from backend.evaluation import score_case, summarize_results  # noqa: E402
from backend.retrieval import run_llm  # noqa: E402
from backend.workflow import run_graph  # noqa: E402
from settings import Settings  # noqa: E402


def main() -> None:
    dataset_path = PROJECT_ROOT / "evals" / "dataset.json"
    cases = json.loads(dataset_path.read_text(encoding="utf-8"))
    settings = Settings()
    results = []

    for case in tqdm(cases, desc="Evaluating support cases", unit="case"):
        case_result = {"id": case["id"], "question": case["question"]}
        for system_name, runner in (
            ("legacy_agent", run_llm),
            ("langgraph", run_graph),
        ):
            started_at = perf_counter()
            response = None
            try:
                response = runner(case["question"], settings)
                answer = response["answer"]
                context = response["context"]
                error = None
            except Exception as exception:  # noqa: BLE001
                answer = ""
                context = []
                error = type(exception).__name__

            latency_seconds = perf_counter() - started_at
            scores = score_case(
                answer=answer,
                context=context,
                expected_section=case["expected_section"],
                should_abstain=case["should_abstain"],
            )
            reciprocal_rank = None
            if case["expected_section"] is not None:
                reciprocal_rank = next(
                    (
                        1 / rank
                        for rank, document in enumerate(context, start=1)
                        if case["expected_section"].casefold()
                        in document.page_content.casefold()
                    ),
                    0.0,
                )
            case_result[system_name] = {
                "answer": answer,
                "expected_section": case["expected_section"],
                "should_abstain": case["should_abstain"],
                **scores,
                "reciprocal_rank": reciprocal_rank,
                "latency_seconds": round(latency_seconds, 3),
                "error": error,
                **(
                    {
                        "route": response.get("route"),
                        "expected_route": case["expected_route"],
                        "citation_valid": response.get("citation_valid"),
                        "citation_repair_count": response.get(
                            "citation_repair_count", 0
                        ),
                    }
                    if system_name == "langgraph" and response is not None
                    else {}
                ),
            }
        results.append(case_result)

    def summarize_system(system_name: str) -> dict:
        system_results = [result[system_name] for result in results]
        summary = summarize_results(system_results)
        reciprocal_ranks = [
            result["reciprocal_rank"]
            for result in system_results
            if result["reciprocal_rank"] is not None
        ]
        summary["mean_reciprocal_rank"] = (
            sum(reciprocal_ranks) / len(reciprocal_ranks) if reciprocal_ranks else None
        )
        if system_name == "langgraph":
            route_results = [
                result for result in system_results if result.get("route") is not None
            ]
            citation_results = [
                result["citation_valid"]
                for result in system_results
                if result.get("citation_valid") is not None
            ]
            repair_counts = [
                result["citation_repair_count"]
                for result in system_results
                if result.get("route") == "knowledge"
            ]
            summary["route_accuracy"] = (
                sum(
                    result["route"] == result["expected_route"]
                    for result in route_results
                )
                / len(route_results)
                if route_results
                else None
            )
            summary["citation_valid_rate"] = (
                sum(citation_results) / len(citation_results)
                if citation_results
                else None
            )
            summary["average_citation_repairs"] = (
                sum(repair_counts) / len(repair_counts) if repair_counts else None
            )
        return summary

    report = {
        "created_at": datetime.now(UTC).isoformat(),
        "chat_model": settings.ollama.llm_model,
        "embedding_model": settings.ollama.embedding_model,
        "top_k": 4,
        "summary": {
            "legacy_agent": summarize_system("legacy_agent"),
            "langgraph": summarize_system("langgraph"),
        },
        "results": results,
    }
    results_dir = PROJECT_ROOT / "evals" / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report_path = results_dir / f"evaluation_{timestamp}.json"
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(json.dumps(report["summary"], indent=2))
    print(f"Report written to {report_path.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
