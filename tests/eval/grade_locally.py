import os
import time
import json
import re
import yaml
from pathlib import Path
from dotenv import load_dotenv
from google import genai
from google.genai import types

def main():
    # Load environment variables
    load_dotenv()
    
    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        print("Error: GOOGLE_API_KEY not found in environment or .env file.")
        return
        
    client = genai.Client(api_key=api_key)
    
    traces_path = Path("artifacts/traces/generated_traces.json")
    config_path = Path("tests/eval/eval_config.yaml")
    output_dir = Path("artifacts/eval_results")
    
    output_dir.mkdir(parents=True, exist_ok=True)
    
    # Load traces
    if not traces_path.exists():
        print(f"Error: Traces file not found at {traces_path}. Please run generate-traces first.")
        return
        
    with open(traces_path, "r", encoding="utf-8") as f:
        traces_data = json.load(f)
        
    # Load config
    if not config_path.exists():
        print(f"Error: Config file not found at {config_path}.")
        return
        
    with open(config_path, "r", encoding="utf-8") as f:
        config_data = yaml.safe_load(f)
        
    metrics = config_data.get("custom_metrics", [])
    metrics_to_run = config_data.get("metrics_to_run", [])
    
    # Filter metrics to run
    active_metrics = [m for m in metrics if m.get("name") in metrics_to_run]
    
    eval_cases = traces_data.get("eval_cases", [])
    results = []
    
    summary = {m_name: {"total": 0, "valid": 0, "error": 0, "scores": []} for m_name in metrics_to_run}
    
    print("\nStarting local LLM-as-judge evaluation...")
    
    for case in eval_cases:
        case_id = case.get("eval_case_id")
        print(f"Evaluating case: {case_id}")
        
        # Extract prompt and response trace
        prompt_text = ""
        parts = case.get("prompt", {}).get("parts", [])
        if parts:
            prompt_text = parts[0].get("text", "")
            
        response_text = ""
        responses = case.get("responses", [])
        if responses:
            response_text = responses[0].get("response", {}).get("parts", [])[0].get("text", "")
            
        case_result = {
            "eval_case_id": case_id,
            "prompt": prompt_text,
            "response": response_text,
            "metric_results": {}
        }
        
        for metric in active_metrics:
            m_name = metric.get("name")
            template = metric.get("prompt_template")
            system_instruction = metric.get("judge_model_system_instruction")
            
            # Format the judge prompt
            judge_prompt = template.format(prompt=prompt_text, response=response_text)
            
            summary[m_name]["total"] += 1
            
            # Retry loop to handle 429 Rate Limits
            max_retries = 5
            for attempt in range(max_retries):
                try:
                    # Introduce a small base delay to help respect the 5 RPM rate limit
                    time.sleep(3)
                    
                    # Call Gemini for grading
                    # Use gemini-2.5-flash as the fallback model for fast/cheap local grading
                    response = client.models.generate_content(
                        model='gemini-2.5-flash',
                        contents=judge_prompt,
                        config=types.GenerateContentConfig(
                            system_instruction=system_instruction,
                            temperature=0.1
                        )
                    )
                    
                    llm_output = response.text or ""
                    
                    # Extract rating and explanation
                    rating_match = re.search(r"Rating:\s*([1-5])", llm_output, re.IGNORECASE)
                    explanation_match = re.search(r"Explanation:\s*(.*)", llm_output, re.IGNORECASE | re.DOTALL)
                    
                    score = int(rating_match.group(1)) if rating_match else None
                    explanation = explanation_match.group(1).strip() if explanation_match else llm_output.strip()
                    
                    if score is not None:
                        summary[m_name]["valid"] += 1
                        summary[m_name]["scores"].append(score)
                    else:
                        summary[m_name]["error"] += 1
                        
                    case_result["metric_results"][m_name] = {
                        "metric_name": m_name,
                        "score": score,
                        "explanation": explanation,
                        "raw_output": llm_output
                    }
                    break
                    
                except Exception as e:
                    if "429" in str(e) and attempt < max_retries - 1:
                        sleep_time = 15 * (attempt + 1)
                        print(f"  Rate limit hit (429) for metric {m_name}. Retrying in {sleep_time} seconds (attempt {attempt + 1}/{max_retries})...")
                        time.sleep(sleep_time)
                    else:
                        print(f"  Error grading metric {m_name}: {e}")
                        summary[m_name]["error"] += 1
                        case_result["metric_results"][m_name] = {
                            "metric_name": m_name,
                            "score": None,
                            "explanation": f"Evaluation error: {str(e)}",
                            "raw_output": None
                        }
                        break
                
        results.append(case_result)
        
    # Write output JSON
    output_json_path = output_dir / "results_local.json"
    output_json_path.write_text(json.dumps({
        "eval_case_results": results,
        "summary": {
            m_name: {
                "total": s["total"],
                "valid": s["valid"],
                "error": s["error"],
                "mean_score": sum(s["scores"]) / len(s["scores"]) if s["scores"] else None
            } for m_name, s in summary.items()
        }
    }, indent=2), encoding="utf-8")
    
    # Print beautiful summary table
    print("\n" + "=" * 80)
    print("                           LOCAL EVALUATION SUMMARY")
    print("=" * 80)
    print(f"{'Metric Name':<25} | {'Total Cases':<12} | {'Valid Cases':<12} | {'Error Cases':<12} | {'Mean Score':<10}")
    print("-" * 80)
    for m_name, s in summary.items():
        mean_str = f"{sum(s['scores'])/len(s['scores']):.2f}" if s["scores"] else "N/A"
        print(f"{m_name:<25} | {s['total']:<12} | {s['valid']:<12} | {s['error']:<12} | {mean_str:<10}")
    print("=" * 80)
    
    # Detailed case explanation output
    print("\n" + "=" * 80)
    print("                           DETAILED CASE ANALYSIS")
    print("=" * 80)
    for res in results:
        print(f"\nCase ID: {res['eval_case_id']}")
        for m_name, m_res in res["metric_results"].items():
            score_str = str(m_res["score"]) if m_res["score"] is not None else "ERROR"
            print(f"  [{m_name}] Score: {score_str}/5")
            print(f"  Explanation: {m_res['explanation']}")
            print("-" * 40)
            
    print(f"\nSaved local evaluation results to: {output_json_path}")

if __name__ == "__main__":
    main()
