#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause
"""Check that cdba-server releases the board however the session ends."""

import fcntl
import os
import pty
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SERVER = os.path.abspath(sys.argv.pop(1))

MSG_SELECT_BOARD = 1
MSG_CONSOLE = 2
MSG_POWER_ON = 4
MSG_BOARD_INFO = 15
MSG_INVALID = 200

CONTROL = """#!/bin/sh
echo "$2 $3" >> "$CDBA_TEST_LOG"
"""


class Session:
    def __init__(self, env, cwd):
        self.proc = subprocess.Popen([SERVER], cwd=cwd, env=env,
                                     stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
        os.set_blocking(self.proc.stdout.fileno(), False)
        os.set_blocking(self.proc.stderr.fileno(), False)
        self.out = b""
        self.err = b""

    def send(self, msg, data=b"", length=None):
        hdr = struct.pack("=BH", msg, len(data) if length is None else length)
        os.write(self.proc.stdin.fileno(), hdr + data)

    def poll(self):
        for name in ("out", "err"):
            try:
                data = os.read(getattr(self.proc, "std" + name).fileno(), 65536)
            except (BlockingIOError, ValueError):
                continue
            setattr(self, name, getattr(self, name) + data)

    def messages(self):
        buf, res = self.out, []
        while len(buf) >= 3:
            msg, length = struct.unpack("=BH", buf[:3])
            if len(buf) < 3 + length:
                break
            res.append((msg, buf[3:3 + length]))
            buf = buf[3 + length:]
        return res


class ServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.board = "test-%d" % os.getpid()
        self.lock = "/tmp/cdba-%s.lock" % self.board
        self.log = os.path.join(self.dir, "log")
        control = os.path.join(self.dir, "control")
        with open(control, "w") as f:
            f.write(CONTROL)
        os.chmod(control, 0o755)
        self.master, slave = pty.openpty()
        self.addCleanup(os.close, slave)
        self.write_config(control, os.ttyname(slave))
        self.clear_events()
        self.env = dict(os.environ, CDBA_TEST_LOG=self.log)
        self.env.pop("CDBA_BOARD", None)
        self.sessions = []
        self.addCleanup(self.finish)

    def write_config(self, control, console):
        with open(os.path.join(self.dir, ".cdba"), "w") as f:
            f.write("devices:\n")
            for board in (self.board, self.board + "-other"):
                f.write("  - board: %s\n    external: %s\n    console: %s\n"
                        "    fastboot: cdba-test-none\n    description: secret\n"
                        % (board, control, console))

    def finish(self):
        for s in self.sessions:
            if s.proc.poll() is None:
                s.proc.kill()
            s.proc.wait()
            for f in (s.proc.stdin, s.proc.stdout, s.proc.stderr):
                try:
                    f.close()
                except OSError:
                    pass
        if self.master is not None:
            os.close(self.master)
        for board in (self.board, self.board + "-other"):
            try:
                os.unlink("/tmp/cdba-%s.lock" % board)
            except FileNotFoundError:
                pass

    def session(self, **env):
        s = Session(dict(self.env, **env), self.dir)
        self.sessions.append(s)
        return s

    def wait(self, cond, timeout=10, what="condition"):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for s in self.sessions:
                s.poll()
            if cond():
                return
            time.sleep(0.02)
        self.fail("timeout waiting for %s; stderr: %r"
                  % (what, self.sessions[-1].err[-500:]))

    def clear_events(self):
        with open(self.log, "w"):
            pass

    def events(self):
        with open(self.log) as f:
            return f.read()

    def power(self):
        return dict(line.split() for line in self.events().splitlines())

    def select(self, s, board=None):
        s.send(MSG_SELECT_BOARD, (board or self.board).encode() + b"\0")
        self.wait(lambda: any(m == MSG_SELECT_BOARD for m, _ in s.messages()),
                  what="board selection")

    def start(self, state):
        s = self.session()
        self.select(s)
        if state == "selected":
            return s
        s.send(MSG_POWER_ON)
        self.wait(lambda: self.power().get("power") == "on", what="power on")
        if state == "powering":
            return s
        self.wait(lambda: self.power().get("key-power") == "off" and
                  self.events().count("key-power on"), what="boot")
        os.write(self.master, b"hello\n")
        self.wait(lambda: any(m == MSG_CONSOLE for m, _ in s.messages()),
                  what="console")
        return s

    def waiter(self):
        s = self.session()
        s.send(MSG_SELECT_BOARD, self.board.encode() + b"\0")
        self.wait(lambda: b"in use" in s.err, what="lock wait")
        return s

    def assert_released(self, s):
        self.wait(lambda: s.proc.poll() is not None, what="server exit")
        self.assertEqual(self.power().get("power"), "off")
        self.assertEqual(self.power().get("usb"), "off")
        with open(self.lock) as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def each_state(self, event, states=("selected", "powering", "running")):
        for state in states:
            with self.subTest(state=state):
                self.clear_events()
                s = self.start(state)
                event(s)
                self.assert_released(s)

    def test_eof(self):
        self.each_state(lambda s: s.proc.stdin.close())

    def test_client_gone(self):
        def event(s):
            s.proc.stdin.close()
            s.proc.stdout.close()
            s.proc.stderr.close()
        self.each_state(event)

    def test_stdout_gone(self):
        s = self.start("running")
        s.proc.stdout.close()
        os.write(self.master, b"more\n")
        self.assert_released(s)

    def test_signals(self):
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGPIPE):
            with self.subTest(signal=sig.name):
                self.each_state(lambda s: s.proc.send_signal(sig))

    def test_repeated_signals(self):
        def event(s):
            while s.proc.poll() is None:
                s.proc.send_signal(signal.SIGTERM)
                time.sleep(0.001)
        self.each_state(event)

    def stall(self, s):
        os.set_blocking(self.master, False)
        idle = 0
        while idle < 20:
            try:
                os.write(self.master, b"x" * 512 + b"\n")
                idle = 0
            except BlockingIOError:
                idle += 1
                time.sleep(0.02)

    def test_stalled_client_killed(self):
        s = self.start("running")
        self.stall(s)
        s.proc.stdin.close()
        s.proc.stdout.close()
        self.assert_released(s)

    def test_stalled_client_sigterm(self):
        s = self.start("running")
        self.stall(s)
        s.proc.send_signal(signal.SIGTERM)
        end = time.monotonic() + 10
        while s.proc.poll() is None and time.monotonic() < end:
            time.sleep(0.02)
        self.assert_released(s)

    def test_socket(self):
        client, server = socket.socketpair()
        self.addCleanup(client.close)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        proc = subprocess.Popen([SERVER], cwd=self.dir, env=self.env,
                                stdin=server, stdout=server,
                                stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        server.close()
        client.settimeout(10)
        stream = client.makefile("rb")

        def receive():
            msg, length = struct.unpack("=BH", stream.read(3))
            return msg, stream.read(length)

        name = self.board.encode() + b"\0"
        client.sendall(struct.pack("=BH", MSG_SELECT_BOARD, len(name)) + name)
        self.assertEqual(receive(), (MSG_SELECT_BOARD, b""))

        sent = b"".join(b"line %d\n" % i for i in range(20000))
        writer = threading.Thread(target=self.write_console, args=(sent,))
        writer.start()
        time.sleep(1)
        received = b""
        while len(received) < len(sent):
            msg, data = receive()
            self.assertEqual(msg, MSG_CONSOLE)
            received += data
        writer.join()
        self.assertEqual(received, sent)

        proc.terminate()
        self.assertEqual(stream.read(), b"")

    def write_console(self, data):
        while data:
            data = data[os.write(self.master, data[:1024]):]

    def test_console_gone(self):
        s = self.start("running")
        os.close(self.master)
        self.master = None
        self.assert_released(s)

    def test_fatal_exit(self):
        self.each_state(lambda s: s.send(MSG_INVALID))

    def test_power_off_failure(self):
        s = self.start("running")
        with open(os.path.join(self.dir, "control"), "a") as f:
            f.write("exit 1\n")
        s.proc.stdin.close()
        self.assert_released(s)

    def test_missing_control(self):
        s = self.start("selected")
        os.unlink(os.path.join(self.dir, "control"))
        s.send(MSG_POWER_ON)
        time.sleep(1)
        s.poll()
        self.assertEqual([m for m, _ in s.messages()].count(MSG_POWER_ON), 1)

    def test_lock_wait(self):
        self.start("running")
        before = self.events()
        events = {"eof": lambda s: s.proc.stdin.close()}
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            events[sig.name] = lambda s, sig=sig: s.proc.send_signal(sig)
        for name, event in events.items():
            with self.subTest(event=name):
                s = self.waiter()
                event(s)
                self.wait(lambda: s.proc.poll() is not None, what="server exit")
                self.assertEqual(self.events(), before)

    def test_lock_handover(self):
        s = self.start("running")
        w = self.waiter()
        s.proc.stdin.close()
        self.wait(lambda: any(m == MSG_SELECT_BOARD for m, _ in w.messages()),
                  what="lock handover")

    def assert_refused(self, s):
        self.wait(lambda: s.proc.poll() is not None, what="server exit")
        self.assertEqual(self.events(), "")



if __name__ == "__main__":
    unittest.main()
