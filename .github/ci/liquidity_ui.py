"""Run real browser acceptance on the disposable bench prepared by Dinext CI."""

import argparse
import json
import os
import platform
import subprocess
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path


SCROLLBAR_CASE = "UI-04 scrolls a large tree with a pinned name column and switches metrics"


def browser(bench, run, env, group, scrollbar_only):
	app = bench / "apps/dinext_projects_pl"
	credentials = Path("/tmp/liquidity-ui-context.json")
	site = "ci.test"
	env["CYPRESS_reporter"] = "junit"
	suffix = "full"
	if group is not None:
		suffix = str(group)
		env["CYPRESS_liquidityGroup"] = str(group)
		env["CYPRESS_liquidityGroupCount"] = "4"
		env["CYPRESS_liquidityTestPattern"] = f"^(?!{SCROLLBAR_CASE}$)"
	elif scrollbar_only:
		suffix = "scrollbar"
		env["CYPRESS_liquidityTestPattern"] = f"^{SCROLLBAR_CASE}$"
	env["CYPRESS_reporterOptions"] = json.dumps(
		{"mochaFile": f"cypress/results/liquidity-{suffix}-[hash].xml", "toConsole": True}
	)

	run("bench", "use", site)
	common = bench / "sites/common_site_config.json"
	config = json.loads(common.read_text())
	config.update(socketio_port=9000, webserver_port=8001, default_site=site)
	common.write_text(json.dumps(config))
	run("bench", "--site", site, "set-config", "developer_mode", "1")
	run("bench", "--site", site, "execute", "dinext_projects_pl.tests.liquidity_ui_helpers.bootstrap")
	log_path = Path(os.environ["RUNNER_TEMP"]) / "liquidity-web.log"
	socket_log = Path(os.environ["RUNNER_TEMP"]) / "liquidity-socketio.log"
	with log_path.open("w") as log, socket_log.open("w") as realtime_log:
		server = subprocess.Popen(
			["bench", "--site", site, "serve", "--port", "8001", "--noreload"],
			cwd=bench,
			env=env,
			stdout=log,
			stderr=subprocess.STDOUT,
		)
		realtime = subprocess.Popen(
			["node", "apps/frappe/socketio.js"],
			cwd=bench,
			env=env,
			stdout=realtime_log,
			stderr=subprocess.STDOUT,
		)
		try:
			deadline = time.monotonic() + 60
			while True:
				if any(process.poll() is not None for process in (server, realtime)):
					raise RuntimeError("Development HTTP/Socket.IO server exited before becoming ready")
				try:
					for url in (
						env["LIQUIDITY_TEST_URL"] + "/api/method/frappe.ping",
						"http://127.0.0.1:9000/socket.io/?EIO=4&transport=polling",
					):
						with urllib.request.urlopen(url, timeout=2) as response:
							assert response.status == 200
					break
				except (urllib.error.URLError, TimeoutError):
					if time.monotonic() > deadline:
						raise RuntimeError("Development server did not become ready") from None
					time.sleep(1)
			run(
				"bench",
				"--site",
				site,
				"run-ui-tests",
				"dinext_projects_pl",
				"--headless",
				"--browser",
				"electron",
			)
		finally:
			for process in (server, realtime):
				process.terminate()
				try:
					process.wait(timeout=15)
				except subprocess.TimeoutExpired:
					process.kill()
					process.wait()
			credentials.unlink(missing_ok=True)

	verify_browser_reports(app / "cypress/results", full=group is None and not scrollbar_only)


def verify_browser_reports(path, *, full):
	reports = sorted(path.rglob("liquidity-*.xml"))
	cases = [case for report in reports for case in ET.parse(report).iter("testcase")]
	assert cases, "No liquidity UI cases ran"
	if full:
		assert len(cases) == 63, f"Expected all 63 UI cases, found {len(cases)}"
	assert len({case.attrib["name"] for case in cases}) == len(cases), "Duplicate UI cases"
	assert not any(case.find(tag) is not None for case in cases for tag in ("failure", "error", "skipped"))
	with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
		summary.write(
			f"### Liquidity UI acceptance\n\n{len(cases)} passed with real ERPNext documents and browser.\n"
		)


def benchmark(run):
	credentials = Path("/tmp/liquidity-ui-context.json")
	site = "ci.test"
	try:
		run("bench", "--site", site, "execute", "dinext_projects_pl.tests.liquidity_ui_helpers.bootstrap")
		run(
			"bench",
			"--site",
			site,
			"execute",
			"dinext_projects_pl.tests.liquidity_benchmark.run",
			"--kwargs",
			json.dumps({"chains": 2000, "repetitions": 5}),
		)
	finally:
		credentials.unlink(missing_ok=True)
	result = json.loads(Path("/tmp/liquidity-benchmark.json").read_text())
	result["runner_environment"] = {
		"platform": platform.platform(),
		"logical_cpus": os.cpu_count(),
		"github_sha": os.environ["GITHUB_SHA"],
		"run_id": os.environ["GITHUB_RUN_ID"],
	}
	(Path(os.environ["RUNNER_TEMP"]) / "liquidity-benchmark.json").write_text(json.dumps(result, indent=2))
	assert result["source_documents"] == 10000 and result["chains"] == 2000
	assert result["user_mode"] == "financier" and result["settings_version"] and result["code_sha256"]
	measurements = result["measurements"]
	assert len(measurements) == 10
	assert all(record["passed"] and record["queries"] > 0 for record in measurements)
	for operation, limit in (("summary", 5), ("details", 2)):
		values = [record["seconds"] for record in measurements if record["operation"] == operation]
		assert len(values) == 5
		with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
			summary.write(f"\n10,000-source {operation}: {values}; target ≤{limit}s for every run.\n")
		assert all(0 < value <= limit for value in values), (operation, values, limit)


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	mode = parser.add_mutually_exclusive_group()
	mode.add_argument("--browser-group", type=int, choices=range(4))
	mode.add_argument("--scrollbar-only", action="store_true")
	mode.add_argument("--benchmark-only", action="store_true")
	mode.add_argument("--verify-reports", type=Path)
	args = parser.parse_args()
	if args.verify_reports is not None:
		verify_browser_reports(args.verify_reports, full=True)
		return

	bench = Path(os.getenv("LIQUIDITY_BENCH_DIR") or Path(os.environ["RUNNER_TEMP"]) / "dinext-test-bench")
	env = dict(os.environ, DEV_SERVER="1", FRAPPE_SITE="ci.test", LIQUIDITY_TEST_URL="http://127.0.0.1:8001")
	for setting in ("ELECTRON_RUN_AS_NODE", "CYPRESS_liquidityTestPattern", "CYPRESS_liquidityGroup", "CYPRESS_liquidityGroupCount"):
		env.pop(setting, None)

	def run(*command):
		subprocess.run(command, cwd=bench, env=env, check=True, timeout=1200)

	if not args.benchmark_only:
		browser(bench, run, env, args.browser_group, args.scrollbar_only)
	if args.browser_group is None and not args.scrollbar_only:
		benchmark(run)


if __name__ == "__main__":
	main()
