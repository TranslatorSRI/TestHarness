"""Translator SRI Automated Test Harness."""

from gevent import monkey

monkey.patch_all()

import json
import os
import sys
import time
from contextlib import nullcontext
from argparse import ArgumentParser, ArgumentTypeError
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from typing import List, Tuple
from urllib.parse import urlparse
from uuid import UUID, uuid4

import gevent
import httpx
from setproctitle import setproctitle
from translator_testing_model.datamodel.pydanticmodel import PerformanceTestCase

from radiator_schema import RunCreate
from test_harness.download import download_tests, load_tests
from test_harness.logger import get_logger, setup_logger
from test_harness.performance_test_runner import PROFILES
from test_harness.radiator_client import RadiatorClient
from test_harness.result_collector import ResultCollector
from test_harness.run import performance_urls, prepare_query_runner, run_tests
from test_harness.slacker import (
    Attachment,
    LocalSlacker,
    Slacker,
    text_attachment,
    warn_about_retired_settings,
)
from test_harness.runner.query_runner import env_map
from test_harness.runner.smart_api_registry import registered_trapi_versions
from test_harness.trapi import (
    AUTO_TRAPI_VERSION,
    DEFAULT_TRAPI_VERSION,
    environment_query_parameters,
    parse_query_parameters,
    trapi_minor_version,
    validate_query_parameters,
)
from test_harness.utils import (
    QUERY_TYPE_PREDICATES,
    TEST_ENVS,
    filter_tests_by_query_type,
)

setproctitle("TestHarness")
setup_logger()

# The harness's exit status answers "did the run happen?", never "did the tests
# pass?". A failed acceptance test or a missed performance checkpoint is a
# *result*: it goes to Slack and the Information Radiator, and a scheduled job
# must not go red for it -- a service being slow is news for the channel, not a
# broken cron. What does earn a non-zero exit is the harness being unable to
# carry out the run at all (bad arguments, a suite that isn't there, nothing
# left to run), because that job produced no results and would otherwise sit
# green and silent indefinitely.
EXIT_OK = 0
EXIT_COULD_NOT_RUN = 1
# The run reached its --time_limit and stopped with tests left to run. Its
# partial results were still reported, but it didn't do the whole run. 124 is
# what timeout(1) exits with.
EXIT_TIME_LIMIT = 124


class TimeLimitReached(BaseException):
    """Raised into the run when its --time_limit runs out. A BaseException,
    like KeyboardInterrupt, so no ``except Exception`` in a runner swallows it
    and carries on with the next test."""


def time_limit(seconds):
    """A context that raises TimeLimitReached in the run after ``seconds``, or
    does nothing for None. gevent's timer interrupts whatever the run is
    waiting on: an ARS poll, a query, or HelmsDeep's output."""
    if seconds is None:
        return nullcontext()
    return gevent.Timeout(max(seconds, 0.001), TimeLimitReached())


def url_type(arg):
    url = urlparse(arg)
    if all((url.scheme, url.netloc)):
        return arg
    raise TypeError("Invalid URL")


def uuid_type(arg):
    try:
        return UUID(arg)
    except ValueError:
        raise ArgumentTypeError(f"Not a UUID: {arg!r}")


def harness_version():
    try:
        return version("sri-test-harness")
    except PackageNotFoundError:
        return None


def log_radiator_outcome(radiator, tests, logger):
    """What reached the radiator against what the suite had, naming any assets
    that never got a result, so a gap in the dashboard can be traced."""
    expected = [
        (test.id, asset.id) for test in tests.values() for asset in test.test_assets
    ]
    for i, line in enumerate(radiator.outcome(expected)):
        (logger.warning if i else logger.info)(line)


def save_radiator_run(radiator, output_dir, prefix, logger, force=False):
    """Save the run for `test-harness-radiator push` if it wasn't uploaded."""
    if force or not radiator.enabled or radiator.upload_failed:
        path = radiator.save(output_dir, prefix=prefix)
        logger.info(
            f"Saved the run for the Information Radiator to {path}; upload it "
            "with `test-harness-radiator push`."
        )


def radiator_headline(radiator, collector) -> Tuple[List[str], List[str]]:
    """What the radiator says about this run against the previous one in its
    series, for Slack: (lines for the top message -- the acceptance pass rate,
    linking to what changed, and any TRAPI version change -- and each
    service's top concurrency, for the thread). Empty when the radiator
    doesn't have the run."""
    if not (collector.has_acceptance_results or collector.has_performance_results):
        return [], []
    summary = radiator.summary()
    if not summary:
        return [], []
    glance, details = [], []
    if collector.has_acceptance_results and summary.get("pass_rate") is not None:
        line = f"Pass rate {summary['pass_rate']:.0%}"
        if summary.get("previous_pass_rate") is not None:
            delta = (summary["pass_rate"] - summary["previous_pass_rate"]) * 100
            line += f" ({delta:+.1f} pts vs the previous run)"
            line += (
                f" · {summary['regressions']} regressions · {summary['fixed']} fixed"
                f" · <{radiator.diff_url}|What changed>"
            )
        glance.append(line)
    if collector.has_performance_results:
        details.extend(_performance_line(p) for p in summary.get("performance") or [])
    change = _trapi_change(
        summary.get("previous_trapi_version"), summary.get("trapi_version")
    )
    if (glance or details) and change:
        glance.append(
            f"TRAPI {change[0]} → {change[1]} since the previous run: some of "
            "these changes may come from the version change"
        )
    return glance, details


def _trapi_change(before, after):
    """(from, to) major.minor TRAPI versions when they differ, else None."""
    if not before or not after:
        return None
    before, after = ".".join(before.split(".")[:2]), ".".join(after.split(".")[:2])
    return (before, after) if before != after else None


def _performance_line(perf: dict) -> str:
    """One service's top concurrency against its previous run."""
    name = perf.get("helmsdeep_target") or perf["host"]
    if perf.get("profile"):
        name += f" ({perf['profile']})"
    if perf.get("error"):
        return f"{name}: run failed: {perf['error']}"
    current = perf.get("max_sustainable_concurrency")
    if current is None:
        line = f"{name}: no stage met the SLO"
    else:
        line = f"{name}: max sustainable concurrency {current:.1f}"
        previous = perf.get("previous_max_sustainable_concurrency")
        if previous is not None:
            line += f" ({current - previous:+.1f} vs the previous run)"
        if perf.get("knee_unsupported"):
            line += " (unsupported, see stage warnings)"
    if perf.get("checkpoints_passed") is not None:
        line += (
            " · checkpoints passed"
            if perf["checkpoints_passed"]
            else " · checkpoints missed"
        )
    return line


def _fmt_duration(seconds: float) -> str:
    minutes, seconds = divmod(int(round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {seconds:02d} s"
    return f"{seconds} s"


def report_summary(
    suite, duration, queried_envs, links, collector, headline=(), stopped=None
) -> str:
    """The top message of a finished run's Slack report: what ran, the
    verdict at a glance, and where to read more. ``stopped`` is a line saying
    why the run ended early, for one that did."""
    envs = ", ".join(env.upper() for env in sorted(queried_envs))
    if stopped:
        lines = [
            f":hourglass: *{suite}* ran out of time on *{envs}* · "
            f"{_fmt_duration(duration)}",
            stopped,
        ]
    else:
        lines = [f"*{suite}* finished on *{envs}* · {_fmt_duration(duration)}"]
    glance = [collector.acceptance_glance(), *headline, collector.performance_glance()]
    lines += [f"> {line}" for line in glance if line]
    return "\n".join(lines) + links


def post_report(
    slacker,
    suite,
    duration,
    queried_envs,
    links,
    radiator,
    collector,
    results_name,
    logger,
    prefix="",
    stopped=None,
):
    """A finished run's report: a message to read at a glance,
    with the radiator's history chart (with ``radiator``), and in its thread
    the details, any other chart and the result files."""
    glance, details = (
        radiator_headline(radiator, collector) if radiator is not None else ([], [])
    )
    performance = collector.performance_details()
    thread = []
    if details or performance:
        thread.append(
            "*Performance details*\n"
            + "".join(f"> {line}\n" for line in details)
            + performance
        )
    charts = (
        history_charts(radiator, collector, suite, prefix)
        if radiator is not None
        else []
    )
    files = charts[1:]
    if collector.has_acceptance_results:
        name = f"{prefix}{results_name}"
        files.append(text_attachment(name, "json", collector.acceptance_stats))
        files.append(text_attachment(name, "csv", collector.acceptance_csv))
    if collector.has_performance_results:
        # HelmsDeep's own summary.json is the authoritative result, so it is
        # uploaded verbatim alongside its HTML report rather than being
        # reformatted into a second, divergent JSON. Each carries the run's
        # checkpoint pass/fail as its comment.
        for filename, content, comment in collector.render_performance_artifacts():
            files.append(Attachment(f"{prefix}{filename}", content, comment))
    slacker.post_thread(
        report_summary(
            suite, duration, queried_envs, links, collector, glance, stopped
        ),
        image=charts[0] if charts else None,
        details=thread,
        files=files,
    )


def history_charts(radiator, collector, suite, prefix) -> List[Attachment]:
    """The run's history charts, from the radiator: the acceptance pass rate
    and each service's top concurrency. Best effort: the report stands
    without them."""
    charts = []
    if collector.has_acceptance_results:
        charts.append(
            (
                radiator.history_png,
                "pass_rate_history.png",
                "Pass-rate history",
                f"Pass-rate history for {suite} up to this run",
            )
        )
    if collector.has_performance_results:
        charts.append(
            (
                radiator.performance_png,
                "concurrency_history.png",
                "Max sustainable concurrency history",
                "Max sustainable concurrency history up to this run",
            )
        )
    attachments = []
    for fetch, filename, title, comment in charts:
        png = fetch()
        if png:
            attachments.append(
                Attachment(
                    f"{prefix}{filename}",
                    png,
                    f"{comment} · <{radiator.run_url}|Open in the Information Radiator>",
                    title,
                )
            )
    return attachments


def main(args):
    """Main Test Harness entrypoint."""
    # the time limit counts from here, so a cycle's budget covers setup too
    started = time.time()
    limit_minutes = args.get("time_limit")
    qid = str(uuid4())[:8]
    logger = get_logger(qid, args["log_level"])
    if bool(args.get("target_url")) != bool(args.get("target")):
        logger.error("--target_url and --target must be provided together.")
        return EXIT_COULD_NOT_RUN
    # Suites are the same in every environment; the run says which to test.
    test_env = args.get("env")
    if test_env not in TEST_ENVS:
        logger.error(f"--env must be one of {', '.join(TEST_ENVS)}.")
        return EXIT_COULD_NOT_RUN
    tests = []
    if "tests_url" in args:
        tests = download_tests(args["suite"], args["tests_url"], logger)
    elif "tests_dir" in args:
        tests = load_tests(args["suite"], args["tests_dir"], logger)
    elif "tests" in args:
        tests = args["tests"]
    else:
        logger.error("Please run this command with `-h` to see the available options.")
        return EXIT_COULD_NOT_RUN

    if len(tests) < 1:
        logger.error("No tests to run. Exiting.")
        return EXIT_COULD_NOT_RUN

    # optionally run only one type of query out of the suite, eg to evaluate a
    # change that only affects drug-treats-disease queries
    query_type = args.get("query_type")
    if query_type is not None:
        tests = filter_tests_by_query_type(tests, query_type, logger)
        if len(tests) < 1:
            logger.error(f"No {query_type} tests to run. Exiting.")
            return EXIT_COULD_NOT_RUN

    # The TRAPI version: given, or (auto) what this environment's services are
    # registered with, while environments are on different versions.
    args["trapi_version"] = resolve_trapi_version(args, test_env, logger)
    # Check the query parameters against the TRAPI version now, so a typo
    # stops the run before any query goes out rather than failing every one.
    try:
        args["query_parameters"] = validate_query_parameters(
            args.get("query_parameters"), args["trapi_version"]
        )
    except ValueError as e:
        logger.error(str(e))
        return EXIT_COULD_NOT_RUN
    # what this environment's queries go out with, eg CI's bypass_cache, for
    # the log and the reports (the query runner adds them per test)
    sent_parameters = environment_query_parameters(args["query_parameters"], test_env)
    if sent_parameters:
        logger.info(
            f"Sending these parameters with every query: "
            f"{json.dumps(sent_parameters)}"
        )

    output_dir = args.get("output_dir") or "test_results"

    # prefix saved/uploaded result filenames with the override target and the
    # query type so runs against different local services, or of different
    # slices of a suite, don't produce indistinguishable files
    target_prefix = ""
    if args.get("target"):
        target_prefix = f"{args['target'].split('infores:')[-1]}_"
    if query_type is not None:
        target_prefix += f"{query_type}_"

    # Run fully locally when asked to, or fall back to local stand-ins when the
    # respective service isn't configured, so developers can run the harness
    # without an Information Radiator or Slack workspace.
    local = args.get("local", False)

    use_local_slacker = local or not Slacker.is_configured()
    if use_local_slacker:
        logger.info(f"Running without Slack; results will be saved to '{output_dir}'.")
        slacker = LocalSlacker(output_dir=output_dir, logger=logger)
    else:
        slacker = Slacker()
    warn_about_retired_settings(logger)
    # Without RADIATOR_URL/RADIATOR_TOKEN, or with --local, the radiator client
    # only records, and the run is saved to --output_dir instead.
    radiator = RadiatorClient(
        base_url=args.get("radiator_url"),
        token=args.get("radiator_token"),
        enabled=not local,
        logger=logger,
    )
    radiator.start_run(
        RunCreate(
            run_id=uuid4(),
            suite=args["suite"],
            env=test_env,
            target=args.get("target"),
            target_url=args.get("target_url"),
            query_type=query_type,
            query_parameters=sent_parameters,
            cycle_id=args.get("cycle_id"),
            trapi_version=args["trapi_version"],
            expected_assets=sum(len(test.test_assets) for test in tests.values()),
            harness_version=harness_version(),
            tests_source=args.get("tests_url") or args.get("tests_dir"),
            started_at=datetime.now().astimezone(),
        )
    )
    if radiator.enabled and not radiator.upload_failed:
        logger.info(
            f"Reporting to the Information Radiator at {radiator.base_url}: "
            f"{radiator.run_url}"
        )
    elif not radiator.enabled:
        logger.info(
            "Not reporting to the Information Radiator ("
            + ("--local" if local else "RADIATOR_URL and RADIATOR_TOKEN aren't set")
            + f"); the run will be saved to {output_dir} for "
            "`test-harness-radiator push`."
        )
    params_note = (
        f"\nQuery parameters: `{json.dumps(sent_parameters)}`"
        if sent_parameters
        else ""
    )
    radiator_link = (
        f"\n<{radiator.run_url}|View in the Information Radiator>"
        if radiator.run_url
        else ""
    )

    collector = ResultCollector(
        test_env, logger, target=args.get("target"), radiator=radiator
    )
    queried_envs = {test_env}
    n_assets = sum(len(test.test_assets) for test in tests.values())
    query_runner, load_note = None, ""
    if any(isinstance(test, PerformanceTestCase) for test in tests.values()):
        # Resolve what the performance tests will load now, for the start
        # message; the run then reuses this registry rather than fetching it
        # again. A failure here only costs the line: the run fetches the
        # registry itself and reports any failure as it always has.
        try:
            query_runner = prepare_query_runner(args, logger)
            urls = performance_urls(tests, query_runner, args, logger)
        except Exception as e:
            logger.warning(f"Couldn't tell which URLs the run will load test: {e}")
            query_runner, urls = None, []
        if urls:
            load_note = "\nLoad testing: " + ", ".join(urls)
    slacker.post_notification(
        messages=[
            f"Running {args['suite']} on {test_env.upper()} ({n_assets} tests, "
            f"{len(tests)} queries, TRAPI {args['trapi_version']})..."
            f"{load_note}{params_note}{radiator_link}"
        ]
    )
    # names the result files: the suite and when it started
    results_name = f"{args['suite']}: {datetime.now().strftime('%Y_%m_%d_%H_%M')}"
    start_time = time.time()
    stopped = None
    remaining = limit_minutes * 60 - (time.time() - started) if limit_minutes else None
    try:
        with time_limit(remaining):
            run_tests(tests, collector, logger, args, query_runner=query_runner)
    except TimeLimitReached:
        stopped = "time_limit"
    except BaseException:
        # Keep what was collected, but leave the run open: a run that died
        # halfway must not read as finished.
        radiator.flush()
        logger.error("The run crashed; the Information Radiator has it as unfinished.")
        log_radiator_outcome(radiator, tests, logger)
        save_radiator_run(radiator, output_dir, target_prefix, logger, force=True)
        raise
    stopped_line = None
    if stopped:
        done = len(radiator.payload.results) + len(radiator.payload.performance)
        stopped_line = (
            f"Stopped at its {limit_minutes:g} min time limit with {done} of "
            f"{n_assets} tests done; the rest didn't run."
        )
        logger.warning(f"The run ran out of time. {stopped_line}")
    # Close out the radiator before Slack, whose failures below would
    # otherwise cost it the run.
    radiator.finish_run(counts=collector.acceptance_report, stopped=stopped)
    log_radiator_outcome(radiator, tests, logger)
    save_radiator_run(radiator, output_dir, target_prefix, logger)

    duration = round(time.time() - start_time, 2)
    post_report(
        slacker,
        args["suite"],
        duration,
        queried_envs,
        radiator_link,
        radiator,
        collector,
        results_name,
        logger,
        prefix=target_prefix,
        stopped=stopped_line,
    )

    if args["json_output"]:
        os.makedirs(output_dir, exist_ok=True)
        report_path = os.path.join(output_dir, f"{target_prefix}test_report.json")
        logger.info(f"Saving report as JSON to {report_path}...")
        with open(report_path, "w") as f:
            json.dump(collector.acceptance_report, f)

    if stopped:
        return EXIT_TIME_LIMIT
    logger.info("All tests have completed!")
    return EXIT_OK


def _query_parameters(value: str):
    """Parse --query_parameters / QUERY_PARAMETERS: JSON, or @file."""
    try:
        return parse_query_parameters(value)
    except (ValueError, OSError) as e:
        raise ArgumentTypeError(str(e))


def resolve_trapi_version(args, test_env, logger) -> str:
    """The TRAPI version to run: as given, or for ``auto``, the newest one the
    environment's ARS (or the --target service) is registered with in
    SmartAPI that the harness speaks. Falls back to the default, saying why."""
    requested = args.get("trapi_version") or DEFAULT_TRAPI_VERSION
    if requested != AUTO_TRAPI_VERSION:
        return requested
    target = args.get("target")
    infores = f"infores:{target.split('infores:')[-1]}" if target else "infores:ars"
    maturity = env_map.get(test_env)
    why = (
        f"{infores} isn't registered in SmartAPI for {test_env} ({maturity}) "
        "with a TRAPI version the harness speaks"
    )
    try:
        versions = []
        for registered in registered_trapi_versions(infores, maturity):
            try:
                trapi_minor_version(registered)
            except ValueError:
                continue
            versions.append(registered)
    except (httpx.HTTPError, ValueError) as e:
        # ValueError: an answer that isn't JSON (eg a proxy's error page)
        versions, why = [], f"couldn't read the SmartAPI registry ({e})"
    if versions:
        others = (
            f" (also registered: {', '.join(versions[1:])})" if versions[1:] else ""
        )
        logger.info(
            f"TRAPI {versions[0]}: what {infores} is registered with for "
            f"{test_env} in SmartAPI{others}"
        )
        if args.get("target_url"):
            # the registry describes the deployed service, not the one at
            # --target_url, which may well be on a different version
            logger.warning(
                f"--trapi_version auto read {infores}'s {test_env} SmartAPI "
                f"entry, not the service at {args['target_url']}. If that "
                "service is on another TRAPI version, pass --trapi_version."
            )
        return versions[0]
    logger.warning(
        f"--trapi_version auto: {why}; using {DEFAULT_TRAPI_VERSION}. Pass "
        "--trapi_version to choose one."
    )
    return DEFAULT_TRAPI_VERSION


def _trapi_version(value: str) -> str:
    """Accept a TRAPI version only if the harness can write queries in it."""
    if value == AUTO_TRAPI_VERSION:
        return value
    try:
        trapi_minor_version(value)
    except ValueError as e:
        raise ArgumentTypeError(str(e))
    return value


def _minutes(value: str) -> float:
    try:
        minutes = float(value)
    except ValueError:
        raise ArgumentTypeError(f"Not a number of minutes: {value!r}")
    if minutes <= 0:
        raise ArgumentTypeError("--time_limit must be more than 0 minutes")
    return minutes


def cli():
    """Parse args and run tests."""
    parser = ArgumentParser(description="Translator SRI Automated Test Harness")

    subparsers = parser.add_subparsers()

    download_parser = subparsers.add_parser(
        "download",
        help="Download tests to run from a URL",
    )

    download_parser.add_argument(
        "suite",
        type=str,
        help="The name/id of the suite(s) to run. Once tests have been downloaded, the test cases in this suite(s) will be run.",
    )

    download_parser.add_argument(
        "--tests_url",
        type=url_type,
        default="https://github.com/NCATSTranslator/Tests/archive/refs/heads/main.zip",
        help="URL to download in order to find the test files",
    )

    load_parser = subparsers.add_parser(
        "load",
        help="Run a test suite from a local JSON file instead of downloading one",
    )

    load_parser.add_argument(
        "suite",
        type=str,
        help=(
            "The name of the local suite to run: the JSON file's name without "
            "the extension, e.g. 'local_acceptance' for "
            "test_suites/local_acceptance.json."
        ),
    )

    load_parser.add_argument(
        "--tests_dir",
        type=str,
        default=None,
        help=(
            "Directory to read the suite from. Defaults to 'test_suites' in "
            "the working directory when it exists, and otherwise to the copy "
            "shipped with the repo, so a checkout's edited suites are found "
            "without this flag."
        ),
    )

    run_parser = subparsers.add_parser("run", help="Run a given set of tests")

    run_parser.add_argument(
        "tests",
        type=json.loads,
        help="The tests to be run, as a JSON string. This is the same structure `download_tests()` returns; to run tests from a file, use the `load` subcommand instead.",
    )

    parser.add_argument(
        "--env",
        required=True,
        choices=TEST_ENVS,
        help=(
            "The environment to test: every query goes to its services. "
            "Suites are the same in every environment."
        ),
    )

    parser.add_argument(
        "--include_skipped",
        action="store_true",
        help=(
            "Run the tests the suite skips too (skip: true on an asset or test "
            "case), eg to see whether the issue behind them is fixed. Without "
            "it they're reported as SKIPPED, with the reason, and not run."
        ),
    )

    parser.add_argument(
        "--radiator_url",
        type=url_type,
        help="URL of the Information Radiator (defaults to $RADIATOR_URL)",
    )

    parser.add_argument(
        "--radiator_token",
        type=str,
        help="Ingest token for the Information Radiator (defaults to $RADIATOR_TOKEN)",
    )

    parser.add_argument(
        "--save_to_dashboard",
        action="store_true",
        help="Have the Test Harness send the test results to the Testing Dashboard",
    )

    parser.add_argument(
        "--target_url",
        type=url_type,
        help=(
            "Override the target service specified in the tests and send all "
            "queries to this URL instead, e.g. http://localhost:8080 for a "
            "locally running service. Must be used with --target."
        ),
    )

    parser.add_argument(
        "--target",
        type=str,
        help=(
            "The infores identifier of the service at --target_url, with or "
            "without the 'infores:' prefix, e.g. shepherd-aragorn or "
            "infores:shepherd-aragorn -- the one it is registered under in "
            "SmartAPI, which --trapi_version auto reads. "
            "Anything other than ars is queried directly as a single service "
            "(POST to <target_url>/query); ars uses the normal ARS "
            "submit/poll flow. Must be used with --target_url."
        ),
    )

    parser.add_argument(
        "--query_type",
        type=str.upper,
        choices=list(QUERY_TYPE_PREDICATES),
        help=(
            "Only run the tests of a single query type: MVP1 for the drug "
            "treats disease queries, MVP2 for the chemical affects gene "
            "queries. Every test in the suite is run if this isn't given. "
            "Mainly useful for local evaluation runs."
        ),
    )

    parser.add_argument(
        "--cycle_id",
        type=uuid_type,
        help=(
            "Mark the run as one step of a run cycle, whose runs share this "
            "id (a UUID). test-harness-cycle sets it; there's no need to pass "
            "it by hand."
        ),
    )

    parser.add_argument(
        "--performance_profile",
        type=str.lower,
        choices=list(PROFILES),
        help=(
            "Which HelmsDeep query profile performance tests run: 'default' "
            "for the layer's own single-class corpus (lookup for KPs, "
            "inferred for ARAs/the ARS), 'mixed' for the 2:1 "
            "inferred/Pathfinder acceptance profile that carries pass/fail "
            "checkpoints, or 'pathfinder' for the two-pinned-endpoint path "
            "queries. Overrides a 'mixed'/'pathfinder' entry in a test case's "
            "test_runner_settings; without either, 'default' is used."
        ),
    )

    parser.add_argument(
        "--trapi_version",
        type=_trapi_version,
        default=AUTO_TRAPI_VERSION,
        help=(
            "TRAPI (SemVer) version to test: queries are written in it and "
            "only services registered for it are queried. 2.0.x or 1.6.x, or "
            "auto (the default): the version the environment's ARS (or the "
            "--target service) is registered with in SmartAPI, falling back "
            f"to {DEFAULT_TRAPI_VERSION}."
        ),
    )

    parser.add_argument(
        "--query_parameters",
        type=_query_parameters,
        default=os.getenv("QUERY_PARAMETERS"),
        help=(
            "Parameters sent with every query, as a JSON object or @file, eg "
            '\'{"timeout": 300, "bypass_cache": true}\'. TRAPI 2.0 queries carry '
            "them in their parameters object (timeout, log_level, bypass_cache, "
            "and any a service defines); TRAPI 1.6 queries carry them as "
            "top-level fields. Queries to CI always add bypass_cache: true "
            "unless it is given here. Defaults to $QUERY_PARAMETERS. Performance "
            "tests pass them to HelmsDeep, which merges them into every query "
            "it sends (CI's automatic bypass_cache is not added there)."
        ),
    )

    parser.add_argument(
        "--time_limit",
        type=_minutes,
        default=None,
        metavar="MINUTES",
        help=(
            "Stop the run after this many minutes, counted from the start, and "
            "report what it got: Slack and the Information Radiator say it ran "
            "out of time, and the harness exits with 124. test-harness-cycle "
            "and test-harness-sweep pass each step what's left of their own "
            "limit. No limit by default."
        ),
    )

    parser.add_argument(
        "--json_output",
        action="store_true",
        help="Save the test results locally in json",
    )

    parser.add_argument(
        "--local",
        action="store_true",
        help=(
            "Run entirely locally without an Information Radiator or Slack. "
            "Test results (CSV/JSON) and artifacts are saved to --output_dir."
        ),
    )

    parser.add_argument(
        "--output_dir",
        type=str,
        default="test_results",
        help=(
            "Directory to save local test results and artifacts when Slack is "
            "not configured or --local is used."
        ),
    )

    parser.add_argument(
        "--log_level",
        type=str,
        choices=["ERROR", "WARNING", "INFO", "DEBUG"],
        help="Level of the logs.",
        default="DEBUG",
    )

    args = parser.parse_args()
    sys.exit(main(vars(args)))


if __name__ == "__main__":
    cli()
