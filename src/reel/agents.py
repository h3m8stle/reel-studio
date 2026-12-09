from dataclasses import dataclass
from json import dumps
from os import O_NOFOLLOW, O_NONBLOCK, O_RDONLY, close, environ, fdopen, fstat, killpg
from os import open as open_fd
from pathlib import Path
from signal import SIGINT, SIGKILL
from stat import S_ISREG
from subprocess import DEVNULL, PIPE, STDOUT, Popen, TimeoutExpired, run
from typing import Protocol, TextIO

from reel.channel import ReelError, StagePrerequisiteError, open_directory_nofollow
from reel.fingerprint import VideoParam
from reel.pipeline import BLOCKED_FILENAME, REVIEW_FILENAME, AgentStage
from reel.stage_environment import IN_STAGE_ENV

BLOCKED_LIMIT = 4096
# How long one agent run may take before it is killed and counted as a failed
# attempt (ADR-0017). A module constant: a channel setting would change the
# channel file format, which needs the owner's approval.
AGENT_TIMEOUT_SECONDS = 45 * 60


class InvalidBlockerError(ReelError):
    """The agent's blocker file does not satisfy the staging contract."""


class AgentTimeoutError(ReelError):
    """An agent run took longer than AGENT_TIMEOUT_SECONDS and was killed."""


def run_agent_process(
    command: list[str], prompt: str, work: Path, env: dict[str, str], log: TextIO, lock_fd: int
) -> int:
    """Run an agent CLI with a time limit and return its exit status.

    The agent runs in its own process group so that a timeout kills every
    process it started; a leftover child would otherwise keep the video lock.
    An interrupt is passed on to the whole group, as the terminal would.
    """
    log.flush()
    process = Popen(
        command,
        cwd=work,
        env=env,
        stdin=PIPE,
        stdout=log,
        stderr=STDOUT,
        pass_fds=(lock_fd,),
        start_new_session=True,
        shell=False,
    )
    try:
        process.communicate(prompt.encode("utf-8"), timeout=AGENT_TIMEOUT_SECONDS)
    except TimeoutExpired as error:
        killpg(process.pid, SIGKILL)
        process.wait()
        raise AgentTimeoutError(f"Agent run timed out after {AGENT_TIMEOUT_SECONDS} seconds.") from error
    except KeyboardInterrupt:
        killpg(process.pid, SIGINT)
        raise
    return process.returncode


class AgentAdapter(Protocol):
    def run(
        self,
        model: str,
        prompt: str,
        work: Path,
        log: TextIO,
        lock_fd: int,
        *,
        images: tuple[Path, ...] = (),
    ) -> int: ...


class CodexAdapter:
    reads_images = True

    def run(
        self,
        model: str,
        prompt: str,
        work: Path,
        log: TextIO,
        lock_fd: int,
        *,
        images: tuple[Path, ...] = (),
    ) -> int:
        env = {**environ, IN_STAGE_ENV: "1"}
        env.pop("CODEX_API_KEY", None)
        env.pop("OPENAI_API_KEY", None)
        codex = ["codex", "-c", 'model_provider="openai"']
        try:
            login = run(
                [*codex, "login", "status"],
                cwd=work,
                env=env,
                stdin=DEVNULL,
                stdout=PIPE,
                stderr=STDOUT,
                text=True,
                errors="replace",
                timeout=10,
                check=False,
                shell=False,
            )
        except FileNotFoundError as error:
            raise StagePrerequisiteError(
                "Codex CLI is unavailable. Install codex and run codex login."
            ) from error
        except OSError as error:
            raise StagePrerequisiteError(f"Cannot launch Codex to check its login: {error}") from error
        except TimeoutExpired as error:
            raise StagePrerequisiteError("Timed out checking Codex login. Run codex login status.") from error
        if login.returncode or "Logged in using ChatGPT" not in login.stdout.splitlines():
            raise StagePrerequisiteError(
                "Codex requires a ChatGPT login. Run codex login with your ChatGPT account."
            )

        command = [
            *codex,
            "-c",
            'approval_policy="never"',
            "-c",
            f'shell_environment_policy.set.{IN_STAGE_ENV}="1"',
            "exec",
            "--sandbox",
            "danger-full-access",
            "--skip-git-repo-check",
            f"--model={model}",
            *(f"--image={image}" for image in images),
            "--",
            "-",
        ]
        return run_agent_process(command, prompt, work, env, log, lock_fd)


AGENT_ADAPTERS: dict[str, AgentAdapter] = {"codex": CodexAdapter()}


@dataclass(frozen=True)
class RejectedOutput:
    note: str
    paths: dict[str, Path]


@dataclass(frozen=True)
class ReviewedOutput:
    """The maker's outputs a review found blocking defects in (ADR-0017)."""

    defects_json: str
    paths: dict[str, Path]
    # The owner's rejection note of this gate cycle, which outranks the defects.
    owner_note: str | None = None


@dataclass(frozen=True)
class ReviewTask:
    """What a review stage needs beyond an ordinary agent stage."""

    target: str
    previous_defects: Path | None
    # The owner's rejection note of this gate cycle, which outranks the rubric.
    owner_note: str | None = None
    video_targets: dict[str, tuple[str, ...] | None] | None = None


def agent_prompt(
    stage: AgentStage,
    instructions: str,
    identity: str,
    inputs: dict[str, Path],
    params: dict[str, VideoParam],
    *,
    used_files: dict[str, Path],
    previous: RejectedOutput | None,
    reviewed: ReviewedOutput | None = None,
    review_task: ReviewTask | None = None,
    item: Path | None = None,
    collections: dict[str, str] | None = None,
) -> str:
    context: dict[str, object] = {
        "stage": stage.id,
        "inputs": {name: str(path) for name, path in inputs.items()},
        "uses": {name: str(path) for name, path in used_files.items()},
        "params": params,
        "outputs": {name: artifact.path for name, artifact in stage.produces.items()},
    }
    if item is not None:
        context["item"] = str(item)
    if collections:
        context["collections"] = collections
    review = ""
    if stage.rubric is not None and review_task is not None:
        context["rubric"] = {
            "criteria": str(used_files[stage.rubric.criteria]),
            "severities": str(used_files[stage.rubric.severities]),
        }
        context["review_target"] = review_task.target
        review = (
            "This is a review stage. The inputs are copies of the artifacts to review. "
            "Judge them against the rubric and record defects; do not fix them. "
            f"Write {REVIEW_FILENAME} as a JSON object with a `defects` list and an optional "
            "`cannot_judge` list. Each defect has `code` (from the severities file), `location`, "
            "`excerpt` (quoted exactly from the artifact), `suggestion`, `target` (the review_target) "
            "and optionally `severity` (higher than the rubric's, never lower) and `status` "
            "(`open` or `resolved`). List each rubric item you cannot judge as "
            '{"item": ..., "reason": ...} instead of guessing. The file has no verdict.\n\n'
        )
        if review_task.video_targets is not None:
            context.pop("review_target")
            context["review_targets"] = review_task.video_targets
            review = review.replace("(the review_target)", "(a stage or stage[item] from review_targets)")
            review += (
                "Read index.json in the evidence directory. For a visual defect use "
                "tile:SHEET:TILE or time:MM:SS.mmm and quote the frame timestamp as the excerpt. "
                "For timed text use narration:START-END or subtitle:START-END in milliseconds "
                "and quote text from the corresponding cue. "
                "Preserve the old location for resolved defects.\n\n"
            )
        if review_task.owner_note is not None:
            review += (
                "The owner rejected an earlier version with the note below. Where it and the "
                "rubric disagree, the owner's note wins.\n"
                f"Owner's rejection note:\n{review_task.owner_note}\n\n"
            )
        if review_task.previous_defects is not None:
            context["previous_defects"] = str(review_task.previous_defects)
            review += (
                "This is not the first review. Repeat each of your previous defects with the same "
                "code, excerpt and target and mark it `open` or `resolved`. Add a new defect only "
                "at blocker severity.\n\n"
            )
    prompt = review + (
        "Run this Reel stage. Read inputs without modifying them. Write every declared output "
        "at its relative path under the current staging directory. Create parent directories as needed. "
        f"If you cannot finish, write the reason in {BLOCKED_FILENAME} at the staging root "
        f"as UTF-8 text of at most {BLOCKED_LIMIT} bytes. "
        "A final chat message does not count as an artifact.\n\n"
        f"Stage context (JSON):\n{dumps(context, ensure_ascii=False, indent=2)}\n\n"
        f"Channel identity (the video's approved G1 positioning):\n{identity}\n\n"
        f"Pack prompt:\n{instructions}\n"
    )
    if previous is not None and not previous.paths:
        prompt += (
            "\nThe owner rejected the last attempt, which left no outputs to revise. "
            f"Follow the owner's rejection note:\n{previous.note}\n"
        )
    elif previous is not None:
        paths = {name: str(path) for name, path in previous.paths.items()}
        prompt += (
            "\nRevise the previous outputs using the owner's rejection note. "
            "Read the previous outputs without modifying them and write replacements to staging.\n"
            f"Previous output paths (JSON):\n{dumps(paths, ensure_ascii=False, indent=2)}\n"
            f"Owner's rejection note:\n{previous.note}\n"
        )
    if reviewed is not None:
        paths = {name: str(path) for name, path in reviewed.paths.items()}
        prompt += (
            "\nRevise the previous outputs to fix the blocking defects a reviewer found. "
            "Read the previous outputs without modifying them and write replacements to staging.\n"
            f"Previous output paths (JSON):\n{dumps(paths, ensure_ascii=False, indent=2)}\n"
            f"Reviewer's blocking defects (JSON):\n{reviewed.defects_json}"
        )
        if reviewed.owner_note is not None:
            prompt += (
                "Where the defects and the owner's rejection note disagree, the owner's note wins.\n"
                f"Owner's rejection note:\n{reviewed.owner_note}\n"
            )
    return prompt


def check_agent_blocked(work: Path) -> None:
    directory_fd = open_directory_nofollow(work, "Agent staging directory")
    try:
        try:
            fd = open_fd(BLOCKED_FILENAME, O_RDONLY | O_NOFOLLOW | O_NONBLOCK, dir_fd=directory_fd)
        except FileNotFoundError:
            return
        except OSError as error:
            raise InvalidBlockerError(
                f"{BLOCKED_FILENAME} must be a regular UTF-8 file in staging."
            ) from error
        with fdopen(fd, "rb") as stream:
            info = fstat(stream.fileno())
            if not S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise InvalidBlockerError(f"{BLOCKED_FILENAME} must be a regular UTF-8 file in staging.")
            contents = stream.read(BLOCKED_LIMIT + 1)
    finally:
        close(directory_fd)
    if len(contents) > BLOCKED_LIMIT:
        raise InvalidBlockerError(f"{BLOCKED_FILENAME} must be at most {BLOCKED_LIMIT} bytes.")
    try:
        reason = contents.decode("utf-8").strip()
    except UnicodeDecodeError as error:
        raise InvalidBlockerError(f"{BLOCKED_FILENAME} must be a regular UTF-8 file in staging.") from error
    if not reason:
        raise InvalidBlockerError(f"{BLOCKED_FILENAME} must explain why the stage is blocked.")
    raise ReelError(f"Agent reported a blocker in {BLOCKED_FILENAME}: {reason}")
