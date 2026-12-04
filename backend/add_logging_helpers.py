import re

with open(r'C:\Users\vkshu\CRITICAL\Equity Indian Market Framework\tradeos-v6-complete\tradeos-v6\backend\swing\brain\engine_agent_base.py', 'r') as f:
    content = f.read()

# Find the EXPORTS section
idx = content.find('# EXPORTS')
if idx > 0:
    # Insert before EXPORTS
    helpers = '''
    def _log_health(self) -> None:
        """Log health status to local files."""
        if not self._local_log:
            return
        try:
            self._local_log.log({
                "trace_id": str(uuid.uuid4())[:8],
                "timestamp": datetime.now().isoformat(),
                "agent_name": self.AGENT_NAME,
                "event_type": "health_update",
                "level": "INFO",
                "message": f"Health: {self._health.status}",
                "outputs": {
                    "status": self._health.status,
                    "total_runs": self._health.total_runs,
                    "total_successes": self._health.total_successes,
                    "consecutive_failures": self._health.consecutive_failures,
                    "avg_duration_ms": round(self._health.avg_duration_ms, 2),
                },
                "metadata": self._health.metadata,
            })
        except Exception:
            pass  # Never fail agent due to logging
    
    def _log_agent_start(self, inputs: dict = None) -> str:
        """Log agent run start. Returns trace_id."""
        if not self._local_log:
            return ""
        try:
            trace_id = str(uuid.uuid4())[:8]
            self._local_log.log_agent_start(inputs=inputs or {})
            return trace_id
        except Exception:
            return ""
    
    def _log_agent_complete(self, trace_id: str, outputs: dict = None, duration_ms: int = None) -> None:
        """Log agent run completion."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_agent_complete(trace_id, outputs=outputs or {}, duration_ms=duration_ms)
        except Exception:
            pass
    
    def _log_agent_error(self, trace_id: str, error: Exception, inputs: dict = None) -> None:
        """Log agent error."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_agent_error(trace_id, error, inputs=inputs or {})
        except Exception:
            pass
    
    def _log_decision(self, trace_id: str, decision: dict) -> None:
        """Log a trading/agent decision."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_decision(trace_id, decision)
        except Exception:
            pass
    
    def _log_model_inference(self, trace_id: str, model_name: str, provider: str,
                             prompt: str, completion: str, prompt_tokens: int,
                             completion_tokens: int, latency_ms: int) -> None:
        """Log LLM/model inference call."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_model_inference(
                trace_id, model_name, provider, prompt, completion,
                prompt_tokens, completion_tokens, latency_ms
            )
        except Exception:
            pass
    
    def _log_data_fetch(self, trace_id: str, table: str, filters: dict,
                        row_count: int, duration_ms: int) -> None:
        """Log data fetch operation."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_data_fetch(trace_id, table, filters, row_count, duration_ms)
        except Exception:
            pass
    
    def _log_data_write(self, trace_id: str, table: str, operation: str,
                        row_count: int, affected_ids: list = None) -> None:
        """Log data write operation."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_data_write(trace_id, table, operation, row_count, affected_ids)
        except Exception:
            pass
    
    def _log_pipeline_step(self, trace_id: str, step_name: str, duration_ms: int,
                           inputs: dict = None, outputs: dict = None,
                           status: str = "completed", error: str = None) -> None:
        """Log pipeline step."""
        if not self._local_log or not trace_id:
            return
        try:
            self._local_log.log_pipeline_step(trace_id, step_name, duration_ms, inputs, outputs, status, error)
        except Exception:
            pass

'''
    new_content = content[:idx] + helpers + content[idx:]
    
    with open(r'C:\Users\vkshu\CRITICAL\Equity Indian Market Framework\tradeos-v6-complete\tradeos-v6\backend\swing\brain\engine_agent_base.py', 'w') as f:
        f.write(new_content)
    print('Logging helpers added successfully')
else:
    print('EXPORTS section not found')