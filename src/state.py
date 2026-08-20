from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple, TypedDict


class GraphState(TypedDict, total=False):
    user_query: str
    user_id: int
    user_role: str
    intent: str
    filters: Dict[str, Any]
    db_results: Dict[str, Any]
    analytics_results: Dict[str, Any]
    ops_results: Dict[str, Any]
    report_payload: Dict[str, Any]
    final_answer: str
    confidence: float
    errors: List[str]
    tool_calls: List[str]
    raw_data: Dict[str, Any]
    response_mode: Optional[str]
    history: List[Tuple[str, str]]
