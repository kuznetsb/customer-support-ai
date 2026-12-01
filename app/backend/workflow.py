"""Bounded support-answer workflow implemented with LangGraph."""

import re
from functools import cache
from typing import Literal, NotRequired, TypedDict

from dependencies.vector_store import get_vector_store_for_settings
from langchain.chat_models import init_chat_model
from langchain_core.documents import Document
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from settings import (
    DatabaseSettings,
    OllamaSettings,
    Settings,
    VectorStoreSettings,
)

MAX_CITATION_REPAIRS = 1
ABSTENTION = "I don't know based on the available support information."
_ABSTENTION_MARKER = "don't know based on the available support information"
_CASUAL_MESSAGES = {
    "hello",
    "hi",
    "hey",
    "good morning",
    "good afternoon",
    "good evening",
    "thanks",
    "thank you",
    "thanks a lot",
    "bye",
    "goodbye",
}
_PRIVATE_ACCOUNT_PATTERN = re.compile(
    r"\b(?:my|our)\s+(?:order|account|renewal|payment|"
    r"tracking(?: number| information| info)?)\b",
    re.IGNORECASE,
)


class SupportState(TypedDict):
    """Values passed between workflow nodes."""

    query: str
    route: NotRequired[Literal["casual", "private", "knowledge"]]
    documents: NotRequired[list[Document]]
    relevance_scores: NotRequired[list[float]]
    answer: NotRequired[str]
    citation_valid: NotRequired[bool]
    citation_repair_count: NotRequired[int]


def _route_query(query: str) -> Literal["casual", "private", "knowledge"]:
    normalized = re.sub(r"[^\w\s]", "", query.casefold()).strip()
    if normalized in _CASUAL_MESSAGES:
        return "casual"
    if _PRIVATE_ACCOUNT_PATTERN.search(query):
        return "private"
    return "knowledge"


def _build_graph(
    database_url: str,
    collection_name: str,
    base_url: str,
    embedding_model: str,
    chat_model_name: str,
    relevance_threshold: float,
):
    """Build and cache a graph for one concrete model/vector-store config."""
    settings = Settings(
        database=DatabaseSettings(url=database_url),
        ollama=OllamaSettings(base_url=base_url, embedding_model=embedding_model),
        vector_store=VectorStoreSettings(
            collection_name=collection_name,
            relevance_threshold=relevance_threshold,
        ),
    )
    model = init_chat_model(
        chat_model_name,
        model_provider="ollama",
        base_url=base_url,
    )
    vector_store = get_vector_store_for_settings(settings)

    def route(state: SupportState) -> dict[str, object]:
        return {"route": _route_query(state["query"])}

    def answer_casual(state: SupportState) -> dict[str, object]:
        return {
            "answer": "Hi! I can help with questions about the Dropship.io platform."
        }

    def answer_private(state: SupportState) -> dict[str, object]:
        return {
            "answer": (
                f"{ABSTENTION} I can't access personal account or order details. "
                "Please check your account or contact support for help with your "
                "specific request."
            )
        }

    def retrieve(state: SupportState) -> dict[str, object]:
        matches = vector_store.similarity_search_with_relevance_scores(
            state["query"], k=4
        )
        documents = [document for document, _ in matches]
        scores = [float(score) for _, score in matches]
        return {"documents": documents, "relevance_scores": scores}

    def relevance_is_sufficient(state: SupportState) -> str:
        scores = state.get("relevance_scores", [])
        if scores and max(scores) >= relevance_threshold:
            return "generate"
        return "abstain"

    def generate(state: SupportState) -> dict[str, object]:
        documents = state.get("documents", [])
        context = "\n\n".join(
            f"[S{index}] Source: {document.metadata.get('source', 'unknown')}; "
            f"Section: {document.metadata.get('section', 'unknown')}\n"
            f"{document.page_content}"
            for index, document in enumerate(documents, start=1)
        )
        repair_count = state.get("citation_repair_count", 0)
        repair_instruction = (
            "Your previous draft did not include valid source citations. "
            "Every factual answer must cite one or more provided sources using "
            "their exact [S#] labels."
            if repair_count
            else "Cite every factual answer using one or more exact [S#] labels."
        )
        response = model.invoke(
            [
                SystemMessage(
                    content=(
                        "You are a customer-support assistant. Answer only from the "
                        "provided support context. If it does not answer the "
                        f"question, respond exactly with: {ABSTENTION}\n"
                        f"{repair_instruction}"
                    )
                ),
                HumanMessage(
                    content=f"Question: {state['query']}\n\nSupport context:\n{context}"
                ),
            ]
        )
        answer = response.content if hasattr(response, "content") else str(response)
        return {"answer": str(answer).strip()}

    def validate_citations(state: SupportState) -> dict[str, object]:
        answer = state.get("answer", "")
        if _ABSTENTION_MARKER in answer.casefold():
            return {"citation_valid": True}

        cited_ids = [int(value) for value in re.findall(r"\[S(\d+)\]", answer)]
        document_count = len(state.get("documents", []))
        valid = bool(cited_ids) and all(
            1 <= value <= document_count for value in cited_ids
        )
        return {"citation_valid": valid}

    def after_validation(state: SupportState) -> str:
        if state.get("citation_valid"):
            return "end"
        if state.get("citation_repair_count", 0) < MAX_CITATION_REPAIRS:
            return "repair"
        return "abstain"

    def prepare_repair(state: SupportState) -> dict[str, object]:
        return {"citation_repair_count": state.get("citation_repair_count", 0) + 1}

    def abstain(state: SupportState) -> dict[str, object]:
        return {"answer": ABSTENTION}

    builder = StateGraph(SupportState)
    builder.add_node("route", route)
    builder.add_node("casual", answer_casual)
    builder.add_node("private", answer_private)
    builder.add_node("retrieve", retrieve)
    builder.add_node("generate", generate)
    builder.add_node("validate_citations", validate_citations)
    builder.add_node("prepare_repair", prepare_repair)
    builder.add_node("abstain", abstain)

    builder.add_edge(START, "route")
    builder.add_conditional_edges(
        "route",
        lambda state: state["route"],
        {"casual": "casual", "private": "private", "knowledge": "retrieve"},
    )
    builder.add_edge("casual", END)
    builder.add_edge("private", END)
    builder.add_conditional_edges(
        "retrieve",
        relevance_is_sufficient,
        {"generate": "generate", "abstain": "abstain"},
    )
    builder.add_edge("generate", "validate_citations")
    builder.add_conditional_edges(
        "validate_citations",
        after_validation,
        {"end": END, "repair": "prepare_repair", "abstain": "abstain"},
    )
    builder.add_edge("prepare_repair", "generate")
    builder.add_edge("abstain", END)
    return builder.compile()


@cache
def _get_graph(
    database_url: str,
    collection_name: str,
    base_url: str,
    embedding_model: str,
    chat_model_name: str,
    relevance_threshold: float,
):
    return _build_graph(
        database_url,
        collection_name,
        base_url,
        embedding_model,
        chat_model_name,
        relevance_threshold,
    )


def run_graph(query: str, settings: Settings) -> dict:
    """Run the bounded support graph and return its answer and trace artifacts."""
    graph = _get_graph(
        settings.database.url,
        settings.vector_store.collection_name,
        settings.ollama.base_url,
        settings.ollama.embedding_model,
        settings.ollama.llm_model,
        settings.vector_store.relevance_threshold,
    )
    result = graph.invoke({"query": query, "citation_repair_count": 0})
    return {
        "answer": result["answer"],
        "context": result.get("documents", []),
        "route": result.get("route"),
        "relevance_scores": result.get("relevance_scores", []),
        "citation_valid": result.get("citation_valid"),
        "citation_repair_count": result.get("citation_repair_count", 0),
    }
