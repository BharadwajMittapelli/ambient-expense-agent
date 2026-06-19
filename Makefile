install:
	uv sync

playground:
	uv run adk web --port 8501

dev:
	uv run python expense_agent/fast_api_app.py

generate-traces:
	uv run python tests/eval/generate_traces.py

grade:
	uv run python tests/eval/grade_locally.py


