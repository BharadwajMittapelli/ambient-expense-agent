import os
import json
from pathlib import Path
from datetime import datetime, timezone
from expense_agent.agent import root_agent
from google.adk import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types as genai_types
from vertexai import types as vertex_types
from vertexai._genai.types.evals import AgentData, ConversationTurn, AgentEvent

def format_event_trace(events):
    formatted = []
    for i, e in enumerate(events):
        e_dict = e.model_dump(mode='json')
        author = e_dict.get("author", "unknown")
        node_path = e_dict.get("node_info", {}).get("path", "")
        output = e_dict.get("output")
        actions = e_dict.get("actions", {})
        route = actions.get("route")
        state_delta = actions.get("state_delta")
        
        formatted.append(f"Event {i} - [{author}] Node: {node_path}")
        if route:
            formatted.append(f"  Route: {route}")
        if state_delta:
            formatted.append(f"  State Delta: {state_delta}")
        if output:
            formatted.append(f"  Output: {output}")
            
        content = e_dict.get("content")
        if content:
            parts = content.get("parts", [])
            for p in parts:
                if p.get("text"):
                    formatted.append(f"  Text: {p.get('text')}")
                if p.get("function_call"):
                    fc = p.get("function_call")
                    formatted.append(f"  Function Call: {fc.get('name')} args: {fc.get('args')}")
                if p.get("function_response"):
                    fr = p.get("function_response")
                    formatted.append(f"  Function Response: {fr.get('name')} response: {fr.get('response')}")
    return "\n".join(formatted)

def main():
    dataset_path = Path("tests/eval/datasets/basic-dataset.json")
    output_path = Path("artifacts/traces/generated_traces.json")
    
    with open(dataset_path, "r", encoding="utf-8") as f:
        dataset = json.load(f)
        
    eval_cases = dataset.get("eval_cases", [])
    populated_cases = []
    
    for i, case in enumerate(eval_cases):
        case_id = case.get("eval_case_id", f"case_{i}")
        prompt_text = case.get("prompt")
        
        print(f"\nRunning case: {case_id}")
        
        # Setup fresh in-memory runner
        s_service = InMemorySessionService()
        runner = Runner(agent=root_agent, session_service=s_service, app_name='expense_agent', auto_create_session=True)
        
        # Build prompt Content
        prompt_content = genai_types.Content(
            role='user',
            parts=[genai_types.Part(text=prompt_text)]
        )
        
        user_id = "eval-user"
        session_id = f"session-{case_id}"
        
        # Run workflow
        initial_events = list(runner.run(user_id=user_id, session_id=session_id, new_message=prompt_content))
        
        all_events = list(initial_events)
        
        # Check if it interrupted for human approval
        interrupt_id = None
        is_injection = False
        for e in initial_events:
            if e.long_running_tool_ids:
                interrupt_id = list(e.long_running_tool_ids)[0]
                e_dict = e.model_dump(mode='json')
                parts = e_dict.get("content", {}).get("parts", [])
                for p in parts:
                    fc = p.get("function_call", {})
                    if fc.get("name") == "adk_request_input":
                        msg_arg = fc.get("args", {}).get("message", "")
                        if "[SECURITY WARNING]" in msg_arg:
                            is_injection = True
                            
        if interrupt_id:
            decision = "reject" if is_injection else "approve"
            print(f"Workflow interrupted. Injection Alert={is_injection}. Automated decision: {decision}")
            
            res_msg = genai_types.Content(
                role="user",
                parts=[genai_types.Part(
                    function_response=genai_types.FunctionResponse(
                        id=interrupt_id,
                        name="adk_request_input",
                        response={"decision": decision}
                    )
                )]
            )
            
            resume_events = list(runner.run(user_id=user_id, session_id=session_id, new_message=res_msg))
            all_events.extend(resume_events)
            
        # Programmatically construct AgentEvents matching vertexai.types.Event schema
        events_objects = []
        for e in all_events:
            e_dict = e.model_dump(mode='json')
            content_dict = e_dict.get("content")
            
            # Construct content object
            content_obj = None
            if content_dict:
                role = content_dict.get("role") or "model"
                parts = []
                for p in content_dict.get("parts") or []:
                    p.pop("thought_signature", None)
                    text = p.get("text")
                    fc = p.get("function_call")
                    fr = p.get("function_response")
                    
                    fc_obj = None
                    if fc:
                        fc_obj = genai_types.FunctionCall(
                            id=fc.get("id"),
                            name=fc.get("name"),
                            args=fc.get("args")
                        )
                        
                    fr_obj = None
                    if fr:
                        fr_obj = genai_types.FunctionResponse(
                            id=fr.get("id"),
                            name=fr.get("name"),
                            response=fr.get("response")
                        )
                        
                    parts.append(genai_types.Part(
                        text=text,
                        function_call=fc_obj,
                        function_response=fr_obj
                    ))
                if not parts:
                    parts = [genai_types.Part(text="")]
                content_obj = genai_types.Content(role=role, parts=parts)
            
            if not content_obj:
                content_obj = genai_types.Content(role="model", parts=[genai_types.Part(text="")])
            
            # Get event timestamp as datetime object
            timestamp_sec = e_dict.get("timestamp")
            dt = datetime.fromtimestamp(timestamp_sec, tz=timezone.utc) if timestamp_sec else datetime.now(timezone.utc)
            
            # Extract state delta
            state_delta = e_dict.get("actions", {}).get("state_delta") or {}
            
            clean_event = AgentEvent(
                author=e_dict.get("author") or "unknown",
                content=content_obj,
                event_time=dt,
                state_delta=state_delta
            )
            events_objects.append(clean_event)
            
        formatted_trace_str = format_event_trace(all_events)
        
        # Build ConversationTurn and AgentData using evals Pydantic models
        turn = ConversationTurn(
            turn_index=0,
            turn_id="turn_0",
            events=events_objects
        )
        
        agent_data = AgentData(
            agents={},
            turns=[turn]
        )
        
        # Build EvalCase
        case_obj = vertex_types.EvalCase(
            eval_case_id=case_id,
            prompt=genai_types.Content(
                role='user',
                parts=[genai_types.Part(text=prompt_text)]
            ),
            agent_data=agent_data,
            responses=[
                vertex_types.ResponseCandidate(
                    response=genai_types.Content(
                        role='model',
                        parts=[genai_types.Part(text=formatted_trace_str)]
                    )
                )
            ]
        )
        populated_cases.append(case_obj)
        
    # Build EvaluationDataset and dump JSON
    dataset_obj = vertex_types.EvaluationDataset(eval_cases=populated_cases)
    
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(dataset_obj.model_dump_json(exclude_none=True), encoding="utf-8")
        
    print(f"\nTrace generation complete. Saved to: {output_path}")

if __name__ == "__main__":
    main()
