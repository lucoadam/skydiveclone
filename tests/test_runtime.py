"""Offline tests for 3-tier memory, priority queue, reflection and threading."""

from __future__ import annotations

import base64
import io
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image  # noqa: E402

import workflow  # noqa: E402
from bar import CommandBar  # noqa: E402
from config import Settings  # noqa: E402
from executor import Executor, GUI_LOCK  # noqa: E402
from memory_store import LongTermMemory, RollingTrajectory, Scratchpad  # noqa: E402
from runtime import AgentRuntime, PerceptionWorker, current_runtime  # noqa: E402
from safety import AbortController, SafetyGate, TaskInterrupted  # noqa: E402
from state_diff import compare_images, image_fingerprint  # noqa: E402
from task_queue import (  # noqa: E402
    BLOCKED,
    DONE,
    IN_PROGRESS,
    PENDING,
    TaskQueue,
    classify_interruption,
)


def image_url(color: str) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


class Shot:
    def __init__(self, url: str = "", context: str = "") -> None:
        self.image_url = url
        self.width = 64
        self.height = 64
        self.context = context


class FakeObserver:
    def __init__(self, frame=None, previous=None) -> None:
        self.frame = frame
        self.previous = previous


class FakeInput:
    def __init__(self, delay: float = 0.0) -> None:
        self.calls = []
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def click(self, x, y, button="left", count=1, keys=None):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(self.delay)
        with self._lock:
            self.active -= 1
        self.calls.append(("click", x, y, button, count))

    def move(self, x, y, duration=None):
        self.calls.append(("move", x, y))


class RuntimeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("SKYDIVE_STATE_DIR")
        os.environ["SKYDIVE_STATE_DIR"] = self.tmp.name
        self.runtime = None

    def tearDown(self) -> None:
        if self.runtime is not None:
            self.runtime.close()
        if self.old_state is None:
            os.environ.pop("SKYDIVE_STATE_DIR", None)
        else:
            os.environ["SKYDIVE_STATE_DIR"] = self.old_state
        self.tmp.cleanup()


class RollingTrajectoryTests(RuntimeTestBase):
    def test_step_and_frame_pruning(self) -> None:
        traj = RollingTrajectory(max_steps=4, max_frames=3)
        for i in range(10):
            traj.add_step(f"action {i}", f"result {i}", changed=i % 2 == 0, summary="delta")
        self.assertEqual(len(traj.steps), 4)
        rendered = traj.render()
        self.assertNotIn("action 0", rendered)
        self.assertIn("action 9", rendered)
        self.assertIn("[screen changed]", rendered)
        for i in range(5):
            traj.add_frame(Shot(image_url("white"), context=f"f{i}"))
        self.assertEqual(len(traj.frames), 3)
        self.assertEqual(traj.frames[-1]["image_url"][:22], "data:image/png;base64,")


class ScratchpadTests(RuntimeTestBase):
    def test_scratchpad_persists_and_resets(self) -> None:
        path = Path(self.tmp.name) / "scratch.json"
        pad = Scratchpad(path)
        pad.reset("Build site")
        pad.write("title", "Restaurant")
        pad.append_log("step", "opened editor")
        reloaded = Scratchpad(path)
        self.assertEqual(reloaded.read("title"), "Restaurant")
        self.assertIn("opened editor", reloaded.render())
        reloaded.reset("Other task")
        self.assertIsNone(reloaded.read("title"))
        self.assertIn("empty", reloaded.render())


class LongTermMemoryTests(RuntimeTestBase):
    def test_preferences_rules_and_summaries(self) -> None:
        path = Path(self.tmp.name) / "long.sqlite3"
        mem = LongTermMemory(path, profile="default")
        self.assertTrue(mem.available)
        mem.remember("exports", "Always save exports to ~/Documents/Reports")
        mem.add_app_rule("TextEdit", "Use plain text format")
        mem.record_summary("Create a restaurant website", "Built homepage and menu")
        snippets = mem.search("Export the restaurant website", limit=8)
        joined = "\n".join(snippets)
        self.assertIn("Always save exports", joined)
        self.assertIn("Create a restaurant website", joined)
        self.assertIn("Use plain text format", "\n".join(mem.search("Open TextEdit", limit=8)))
        # Persistence across instances
        again = LongTermMemory(path, profile="default")
        self.assertTrue(any("exports" in item for item in again.search("exports")))
        # No stopword-only match leaks unrelated task summaries
        self.assertNotIn("past task", "\n".join(again.search("What is visible?", limit=8)))


class TaskQueueTests(RuntimeTestBase):
    def test_priority_statuses_and_restore(self) -> None:
        queue = TaskQueue(["Search topic", "Create video", "Upload"])
        first = queue.start()
        self.assertEqual(first.title, "Search topic")
        self.assertEqual(first.status, IN_PROGRESS)
        queue.set_status(first.id, DONE, result="done")
        second = queue.next_pending()
        self.assertEqual(second.title, "Create video")
        urgent = queue.preempt("Answer new request")
        self.assertEqual(queue.items()[0].title, "Answer new request")
        self.assertEqual(urgent.priority, 1000)
        blocked = queue.block_current("No visible change")
        self.assertEqual(blocked.status, BLOCKED)
        resumed = queue.resume_blocked()
        self.assertEqual(resumed.status, IN_PROGRESS)
        snapshot = queue.snapshot()
        restored = TaskQueue()
        restored.restore(snapshot, current_task="old")
        self.assertEqual(restored.snapshot(), snapshot)
        restored.cancel_all("cancelled")
        statuses = {item.status for item in restored.items()}
        self.assertIn("cancelled", statuses)
        self.assertNotIn(PENDING, statuses)
        self.assertNotIn(IN_PROGRESS, statuses)

    def test_interrupt_classification(self) -> None:
        self.assertEqual(classify_interruption("stop"), "cancel")
        self.assertEqual(classify_interruption("cancel this"), "cancel")
        self.assertEqual(classify_interruption("update the title"), "update")
        self.assertEqual(classify_interruption("open Notes instead"), "preempt")


class StateDiffTests(RuntimeTestBase):
    def test_pixel_diff(self) -> None:
        white = Image.new("RGB", (64, 64), "white")
        black = Image.new("RGB", (64, 64), "black")
        same, summary = compare_images(image_fingerprint(white), image_fingerprint(white))
        self.assertFalse(same)
        changed, summary = compare_images(image_fingerprint(white), image_fingerprint(black))
        self.assertTrue(changed)
        self.assertIn("pixel delta", summary)


class ExecutorInternalTests(RuntimeTestBase):
    def test_note_and_remember_actions(self) -> None:
        self.runtime = AgentRuntime(Settings(memory=True))
        with self.runtime.active():
            inp = FakeInput()
            ex = Executor(
                inp,
                SafetyGate(auto_approve=True),
                point_width=100,
                point_height=100,
            )
            self.assertIn("saved", ex.perform({"type": "write_note", "key": "dish", "value": "pasta"}))
            self.assertEqual(self.runtime.scratchpad.read("dish"), "pasta")
            self.assertIn("pasta", ex.perform({"type": "read_notes"}))
            ex.perform({"type": "remember", "key": "exports", "value": "~/Reports"})
            ex.perform({"type": "remember", "key": "app:TextEdit", "value": "plain text"})
            self.assertEqual(inp.calls, [])
        self.assertTrue(any("exports" in row for row in self.runtime.longterm.all_preferences()))
        self.assertTrue(any("TextEdit" in row for row in self.runtime.longterm.all_preferences()))


class ReflectionTests(RuntimeTestBase):
    def test_two_unchanged_actions_create_failure_and_block_queue(self) -> None:
        self.runtime = AgentRuntime(Settings(memory=True))
        self.runtime.begin_task("Type hello")
        self.runtime.set_milestones(["Click field", "Type text"])
        observer = FakeObserver(frame=Image.new("RGB", (64, 64), "white"), previous=set())
        white_shot = Shot(image_url("white"))
        for _ in range(2):
            self.runtime.begin_action({"type": "click", "x": 10, "y": 10}, observer)
            self.runtime.set_action_result("click left at (10, 10)")
            result = self.runtime.finish_action(white_shot, observer)
            self.assertFalse(result["changed"])
        self.assertEqual(self.runtime.unchanged_count, 2)
        self.assertIn("No visible change", self.runtime.scratchpad.read("failure"))
        self.assertEqual(self.runtime.queue.current().status, BLOCKED)
        self.assertIn("Reflection feedback", self.runtime.system_context())
        # A changed action resets the counter and unblocks the queue item.
        black_shot = Shot(image_url("black"))
        self.runtime.begin_action({"type": "type", "text": "hi"}, observer)
        self.runtime.set_action_result('type "hi"')
        result = self.runtime.finish_action(black_shot, observer)
        self.assertTrue(result["changed"])
        self.assertEqual(self.runtime.unchanged_count, 0)
        self.assertEqual(self.runtime.queue.current().status, IN_PROGRESS)

    def test_trajectory_and_scratchpad_in_prompt_context(self) -> None:
        self.runtime = AgentRuntime(Settings(memory=True))
        self.runtime.begin_task("Build page")
        self.runtime.set_milestones(["Open editor", "Write content"])
        self.runtime.longterm.remember("exports", "Save exports to ~/Reports")
        self.runtime.begin_task("Export page report", milestones=["Export"])
        self.runtime.scratchpad.write("draft", "hello")
        with self.runtime.active():
            prompt = workflow.build_action_prompt("Export page report", ["Export"])
            self.assertIn("Long-term persistent memory", prompt)
            self.assertIn("Save exports", prompt)
            self.assertIn("Scratchpad", prompt)
            self.assertIn("hello", prompt)
            self.assertIn("Priority task queue", prompt)
        self.assertIsNone(current_runtime())


class ThreadingTests(RuntimeTestBase):
    def test_gui_executor_is_serialized(self) -> None:
        inp = FakeInput(delay=0.05)
        ex = Executor(inp, SafetyGate(auto_approve=True), point_width=100, point_height=100)
        errors = []

        def worker() -> None:
            try:
                ex.perform({"type": "click", "x": 10, "y": 10})
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(inp.max_active, 1)
        self.assertEqual(len(inp.calls), 3)
        self.assertIsInstance(GUI_LOCK, type(threading.RLock()))

    def test_perception_worker_thread(self) -> None:
        seen = []

        worker = PerceptionWorker(
            lambda: Image.new("RGB", (64, 64), "white"),
            interval=0.25,
            on_fingerprint=seen.append,
        )
        worker.start()
        time.sleep(0.4)
        worker.stop()
        latest = worker.latest()
        self.assertGreaterEqual(latest["frames"], 1)
        self.assertIsNotNone(latest["fingerprint"])
        self.assertGreaterEqual(len(seen), 1)

    def test_worker_pool_and_summary(self) -> None:
        self.runtime = AgentRuntime(Settings(memory=True))
        self.runtime.begin_task("Deploy portfolio website")
        self.runtime.complete_task("Deployed and verified")
        self.runtime.wait_workers(timeout=3.0)
        rows = self.runtime.longterm.search("Deploy portfolio website", limit=5)
        self.assertTrue(any("Deployed and verified" in row for row in rows))


class InterruptTests(RuntimeTestBase):
    def test_abort_hook_raises_task_interrupted(self) -> None:
        self.runtime = AgentRuntime(Settings(memory=True))
        abort = AbortController()
        abort.interrupt_check = self.runtime.check_interrupt
        abort.check()
        self.runtime.request_interrupt("Open Notes")
        with self.assertRaises(TaskInterrupted) as ctx:
            abort.check()
        self.assertEqual(ctx.exception.message, "Open Notes")
        self.assertEqual(self.runtime.pop_interrupt(), "Open Notes")
        abort.check()

    def test_suspend_and_resume(self) -> None:
        self.runtime = AgentRuntime(Settings(memory=True))
        self.runtime.begin_task("Old task")
        self.runtime.set_milestones(["Step A", "Step B"])
        self.runtime.scratchpad.write("old", "kept")
        self.runtime.suspend()
        self.runtime.begin_task("New task")
        self.runtime.set_milestones(["New step"])
        self.assertTrue(self.runtime.has_suspended())
        restored = self.runtime.resume_suspended()
        self.assertEqual(restored["task"], "Old task")
        self.assertEqual(self.runtime.scratchpad.read("old"), "kept")
        self.assertEqual([item.title for item in self.runtime.queue.items()], ["Step A", "Step B"])


class PreemptionIntegrationTests(RuntimeTestBase):
    def test_new_message_preempts_and_resumes_old_task(self) -> None:
        import skydive

        settings = Settings(
            bar=True, provider="gemini", gemini_api_key="fixture", mode="auto"
        )
        bar = Mock(enabled=True)
        bar.next_event.side_effect = [
            {"event": "submit", "text": "Task A"},
            {"event": "quit"},
        ]
        tasks = []

        def fake_run(self, task):
            tasks.append(task)
            if len(tasks) == 1:
                rt = current_runtime()
                self_test.assertIsNotNone(rt)
                rt.request_interrupt("Task B")
                rt.check_interrupt()
            if len(tasks) == 2:
                self_test.assertEqual(task, "Task B")
                return "B done"
            self_test.assertIn("Resume the interrupted task: Task A", task)
            return "A resumed"

        self_test = self
        with patch("skydive.Settings.from_env", return_value=settings), patch(
            "bar.CommandBar", return_value=bar
        ), patch("overlay.Overlay"), patch("input_mac.MacInput"), patch(
            "screen.ScreenCapture"
        ) as capture, patch("safety.AbortController.start"), patch(
            "safety.AbortController.wait"
        ), patch(
            "mac_apps.foreground_identity", return_value=("Editor", "test.editor")
        ), patch(
            "input_mac.current_position", return_value=(1, 2)
        ), patch("gemini_agent.GeminiAgent.run", new=fake_run), redirect_stdout(io.StringIO()):
            capture.return_value.point_width = 800
            capture.return_value.point_height = 600
            capture.return_value.scale_x = 1.0
            capture.return_value.scale_y = 1.0
            rc = skydive.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(len(tasks), 3)


class BarListenerTests(RuntimeTestBase):
    def test_listener_consumes_interrupt_events(self) -> None:
        bar = CommandBar(enabled=False)
        received = []

        def listener(msg):
            received.append(msg)
            return msg.get("event") == "interrupt"

        bar.listener = listener
        bar._proc = type(
            "Proc",
            (),
            {
                "stdout": [
                    '{"event":"interrupt","text":"open notes"}\n',
                    '{"event":"submit","text":"later"}\n',
                ],
                "poll": lambda self: 0,
            },
        )()
        bar._reader()
        self.assertEqual(len(received), 2)
        first = bar.next_event()
        self.assertEqual(first["event"], "submit")
        self.assertEqual(bar.next_event()["event"], "eof")


if __name__ == "__main__":
    unittest.main()
