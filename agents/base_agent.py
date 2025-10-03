"""Base Agent class implementing ADK-inspired architecture with Ultrathink reasoning."""

import asyncio
import json
import logging
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import structlog
import google.generativeai as genai
from langchain_google_genai import ChatGoogleGenerativeAI


@dataclass
class AgentState:
    """Agent state for persistence across operations."""
    agent_id: str
    last_execution: datetime
    memory: Dict[str, Any]
    metrics: Dict[str, float]
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "last_execution": self.last_execution.isoformat(),
            "memory": self.memory,
            "metrics": self.metrics
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'AgentState':
        return cls(
            agent_id=data["agent_id"],
            last_execution=datetime.fromisoformat(data["last_execution"]),
            memory=data["memory"],
            metrics=data["metrics"]
        )


@dataclass 
class UltrathinkResult:
    """Result from Ultrathink reasoning process."""
    primary_path: Dict[str, Any]
    alternative_paths: List[Dict[str, Any]]
    confidence_score: float
    reasoning_tokens: int
    final_decision: Dict[str, Any]


class AgentMemory:
    """Persistent memory system for agents."""
    
    def __init__(self, agent_id: str, storage_path: str = "./memory"):
        self.agent_id = agent_id
        self.storage_path = Path(storage_path)
        self.storage_path.mkdir(exist_ok=True)
        self.memory_file = self.storage_path / f"{agent_id}_memory.json"
        self._memory: Dict[str, Any] = self._load_memory()
    
    def _load_memory(self) -> Dict[str, Any]:
        """Load memory from persistent storage."""
        if self.memory_file.exists():
            try:
                with open(self.memory_file, 'r') as f:
                    return json.load(f)
            except Exception as e:
                logging.warning(f"Failed to load memory for {self.agent_id}: {e}")
        return {}
    
    def save_memory(self) -> None:
        """Save memory to persistent storage."""
        try:
            with open(self.memory_file, 'w') as f:
                json.dump(self._memory, f, indent=2, default=str)
        except Exception as e:
            logging.error(f"Failed to save memory for {self.agent_id}: {e}")
    
    def store(self, key: str, value: Any) -> None:
        """Store a value in memory."""
        self._memory[key] = value
        self.save_memory()
    
    def retrieve(self, key: str, default: Any = None) -> Any:
        """Retrieve a value from memory."""
        return self._memory.get(key, default)
    
    def update(self, updates: Dict[str, Any]) -> None:
        """Update multiple memory values."""
        self._memory.update(updates)
        self.save_memory()
    
    def get_history(self, key: str, limit: int = 100) -> List[Any]:
        """Get historical values for a key."""
        history = self._memory.get(f"{key}_history", [])
        return history[-limit:]
    
    def append_to_history(self, key: str, value: Any) -> None:
        """Append a value to historical data."""
        history_key = f"{key}_history"
        history = self._memory.get(history_key, [])
        history.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "value": value
        })
        self._memory[history_key] = history
        self.save_memory()


class BaseAgent(ABC):
    """Base agent class implementing ADK-inspired architecture."""
    
    def __init__(
        self,
        agent_id: str,
        model_name: Optional[str] = None,
        project_id: Optional[str] = None,  # retained for compatibility
        location: str = "us-central1",  # retained for compatibility
        memory_path: str = "./memory",
        google_api_key: Optional[str] = None,
    ):
        self.agent_id = agent_id
        self.logger = structlog.get_logger().bind(agent_id=agent_id)
        self.memory = AgentMemory(agent_id, memory_path)

        # Resolve Google AI Studio API key (Google API key)
        self.google_api_key = google_api_key or os.environ.get("GOOGLE_API_KEY")
        if not self.google_api_key:
            raise ValueError(
                "GOOGLE_API_KEY is not set. Provide a Google AI Studio API key via the "
                "google_api_key argument or the environment variable GOOGLE_API_KEY."
            )

        self.model_name = self._resolve_model_name(model_name)

        # Initialize LLM for Ultrathink reasoning
        self.llm = ChatGoogleGenerativeAI(
            model=self.model_name,
            max_output_tokens=8192,
            temperature=0.1,
            api_key=self.google_api_key,
        )
        
        self.state = AgentState(
            agent_id=agent_id,
            last_execution=datetime.now(timezone.utc),
            memory={},
            metrics={}
        )
        
        self._load_state()

    def _resolve_model_name(self, override: Optional[str]) -> str:
        """Determine which Gemini model to use, preferring overrides and available models."""
        candidate = override or os.environ.get("GEMINI_MODEL")
        if candidate:
            return self._normalize_model_name(candidate)

        return self._auto_select_model()

    def _normalize_model_name(self, name: str) -> str:
        normalized = name.strip()
        if not normalized.lower().startswith("models/"):
            normalized = f"models/{normalized}"
        return normalized

    def _auto_select_model(self) -> str:
        """Auto-select the best available Gemini model accessible with the API key."""
        preferred_order = [
            "models/gemini-2.5-pro",
            "models/gemini-2.5-flash",
            "models/gemini-pro-latest",
            "models/gemini-flash-latest",
            "models/gemini-pro",
            "models/gemini-flash",
        ]

        try:
            genai.configure(api_key=self.google_api_key)
            available_models = {model.name for model in genai.list_models()}
        except Exception as exc:  # pragma: no cover - network dependent
            self.logger.warning(
                "Unable to enumerate Gemini models; using default",
                error=str(exc),
            )
            return preferred_order[0]

        for preferred in preferred_order:
            if preferred in available_models:
                return preferred

        # Fallback: attempt to match by suffix in case API omits the prefix
        for preferred in preferred_order:
            suffix = preferred.split("/", 1)[-1]
            for available in available_models:
                if available.endswith(suffix):
                    return available

        return preferred_order[0]

    def _load_state(self) -> None:
        """Load agent state from memory."""
        state_data = self.memory.retrieve("agent_state")
        if state_data:
            try:
                self.state = AgentState.from_dict(state_data)
            except Exception as e:
                self.logger.warning("Failed to load agent state", error=str(e))
    
    def _save_state(self) -> None:
        """Save agent state to memory."""
        self.state.last_execution = datetime.now(timezone.utc)
        self.memory.store("agent_state", self.state.to_dict())
    
    async def ultrathink_reasoning(
        self,
        problem: str,
        context: Dict[str, Any],
        num_paths: int = 3
    ) -> UltrathinkResult:
        """
        Implement Ultrathink reasoning with ParaThinker framework.
        Generate multiple independent reasoning paths to avoid cognitive tunnel vision.
        """
        self.logger.info("Starting Ultrathink reasoning", problem=problem, num_paths=num_paths)
        
        # Generate multiple independent reasoning paths
        reasoning_paths = []
        
        for i in range(num_paths):
            path_prompt = f"""
            You are reasoning about this problem using Path {i+1} of {num_paths}.
            
            Problem: {problem}
            Context: {json.dumps(context, indent=2)}
            
            For this reasoning path, approach the problem from a unique angle:
            Path 1: Focus on immediate risks and quick wins
            Path 2: Consider long-term strategic implications  
            Path 3: Analyze edge cases and potential failures
            
            Provide detailed reasoning (up to 10,000 tokens) including:
            1. Your unique perspective on this problem
            2. Key factors and considerations
            3. Potential solutions and approaches
            4. Risk assessment and confidence level
            5. Recommended action with justification
            
            Be thorough and independent in your reasoning.
            """
            
            try:
                response = await self.llm.ainvoke(path_prompt)
                reasoning_paths.append({
                    "path_id": i + 1,
                    "reasoning": response.content,
                    "timestamp": datetime.now(timezone.utc).isoformat()
                })
            except Exception as e:
                self.logger.error(f"Failed to generate reasoning path {i+1}", error=str(e))
        
        # Synthesize all paths into final decision
        synthesis_prompt = f"""
        You have {len(reasoning_paths)} independent reasoning paths about this problem:
        
        Problem: {problem}
        
        Reasoning Paths:
        {json.dumps(reasoning_paths, indent=2)}
        
        Now synthesize these paths into a final decision:
        1. Identify common themes and agreements across paths
        2. Resolve any conflicts or disagreements
        3. Assign confidence scores (0-1) to each key insight
        4. Make a final decision with clear justification
        5. Provide specific action recommendations
        
        Return your response as JSON with this structure:
        {{
            "final_decision": "your decision",
            "confidence_score": 0.85,
            "key_insights": ["insight1", "insight2"],
            "action_plan": ["action1", "action2"],
            "risk_factors": ["risk1", "risk2"],
            "justification": "detailed explanation"
        }}
        """
        
        synthesis_response = await self.llm.ainvoke(synthesis_prompt)
        final_decision = self._parse_json_response(synthesis_response.content)
        
        # Calculate total reasoning tokens (approximation)
        total_tokens = sum(len(path.get("reasoning", "")) // 4 for path in reasoning_paths)
        total_tokens += len(synthesis_response.content) // 4 if 'synthesis_response' in locals() else 0

        result = UltrathinkResult(
            primary_path=reasoning_paths[0] if reasoning_paths else {},
            alternative_paths=reasoning_paths[1:] if len(reasoning_paths) > 1 else [],
            confidence_score=final_decision.get("confidence_score", 0.5),
            reasoning_tokens=total_tokens,
            final_decision=final_decision
        )
        
        # Store reasoning result in memory
        self.memory.append_to_history("ultrathink_results", asdict(result))
        
        self.logger.info(
            "Completed Ultrathink reasoning",
            confidence=result.confidence_score,
            tokens_used=result.reasoning_tokens
        )
        
        return result
    
    @abstractmethod
    async def execute(self, **kwargs) -> Dict[str, Any]:
        """Execute the agent's primary function."""
        pass
    
    async def communicate(self, message: str, target_agent: Optional[str] = None) -> None:
        """Send a message to another agent or broadcast."""
        comm_data = {
            "from": self.agent_id,
            "to": target_agent or "broadcast",
            "message": message,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        
        self.memory.append_to_history("communications", comm_data)
        self.logger.info("Message sent", **comm_data)
    
    def update_metrics(self, metrics: Dict[str, float]) -> None:
        """Update agent performance metrics."""
        self.state.metrics.update(metrics)
        self.memory.store("metrics", self.state.metrics)
        self._save_state()
    
    def get_performance_summary(self) -> Dict[str, Any]:
        """Get agent performance summary."""
        return {
            "agent_id": self.agent_id,
            "last_execution": self.state.last_execution,
            "metrics": self.state.metrics,
            "memory_size": len(self.memory._memory),
            "ultrathink_history": len(self.memory.get_history("ultrathink_results"))
        }
    
    async def health_check(self) -> Dict[str, Any]:
        """Perform agent health check."""
        try:
            # Test LLM connectivity
            test_response = await self.llm.ainvoke("Hello, respond with 'OK' if you're working.")
            llm_status = "healthy" if "OK" in test_response.content else "degraded"
        except Exception as e:
            llm_status = f"error: {str(e)}"

        return {
            "agent_id": self.agent_id,
            "status": "healthy" if llm_status == "healthy" else "degraded",
            "llm_status": llm_status,
            "memory_accessible": self.memory.memory_file.exists(),
            "last_execution": self.state.last_execution,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def _parse_json_response(self, raw_content: Optional[str]) -> Dict[str, Any]:
        """Best-effort parsing of LLM JSON output with helpful fallbacks."""
        content = (raw_content or "").strip()
        if not content:
            self.logger.error("LLM returned empty response to JSON prompt")
            return {
                "final_decision": "Unable to synthesize - empty response",
                "confidence_score": 0.0,
                "error": "empty_response",
            }

        # Try direct JSON parse first
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            pass

        # Attempt to extract JSON from markdown/code fences
        json_candidate = self._extract_json_block(content)
        if json_candidate:
            try:
                return json.loads(json_candidate)
            except json.JSONDecodeError:
                self.logger.warning(
                    "Failed to parse JSON from extracted block",
                    preview=json_candidate[:200],
                )

        self.logger.error(
            "LLM response was not valid JSON",
            preview=content[:200],
        )
        return {
            "final_decision": "Unable to synthesize - invalid JSON",
            "confidence_score": 0.0,
            "raw_response": content,
            "error": "invalid_json",
        }

    @staticmethod
    def _extract_json_block(content: str) -> Optional[str]:
        """Extract JSON-looking block from a larger response."""
        fence_pattern = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
        match = fence_pattern.search(content)
        if match:
            return match.group(1).strip()

        brace_pattern = re.compile(r"\{[\s\S]*\}")
        match = brace_pattern.search(content)
        if match:
            return match.group(0).strip()

        return None
