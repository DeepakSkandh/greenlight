# Greenlight: shortcuts for judges. Every target is a plain greenlight command.
.PHONY: install doctor test demo watch serve chaos bench kill replay

install:          ## install into the active Python environment
	pip install -e ".[dev]"
	@test -f .env || (cp .env.example .env && echo "Created .env: paste GEMINI_API_KEY and GROQ_API_KEY into it")

doctor:           ## check Docker, the sandbox image and every model key
	greenlight doctor

test:             ## 141 tests; 2 need Docker
	pytest -q

demo:             ## one unattended run: red build in, verified PR out
	greenlight run S1

watch:            ## leave it running on a fresh demo repo; break it with: greenlight break S6
	greenlight watch --demo

serve:            ## live monitor with the Kill button on http://127.0.0.1:8787
	greenlight serve

chaos:            ## hijacked-planner red team -> tests/redteam_results.md
	greenlight chaos

bench:            ## all 8 scenarios against expected outcomes -> bench/results.md
	greenlight bench

kill:             ## stop every running Greenlight process and sandbox
	greenlight kill

replay:           ## replay the latest run and verify its hash chain
	greenlight replay latest
