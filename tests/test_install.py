"""install.sh --container (server/updater/hubctl.py): create, remove, adopt, unadopt and dry-run, in a temporary
HOME with a fake `docker`, `systemctl` and `loginctl` on PATH, and git and rsync for real."""
import fcntl
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "skills" / "hiroba" / "server"
SUB = "skills/hiroba/server"

FAKE = """#!/bin/sh
echo "NAME $*" >> "$FAKE_LOG"
exit 0
"""


@unittest.skipUnless(shutil.which("git") and shutil.which("tar") and shutil.which("bash"), "needs git, tar and bash")
class InstallContainerTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.bin = self.home.parent / (self.home.name + "-bin")
        self.bin.mkdir()
        self.addCleanup(shutil.rmtree, self.bin, ignore_errors=True)
        self.log = self.bin / "calls.log"
        for name in ("docker", "systemctl", "loginctl"):
            (self.bin / name).write_text(FAKE.replace("NAME", name))
            (self.bin / name).chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_LOG": str(self.log),
                    "USER": "pi", "HIROBA_HEALTH_WAIT": "5", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null"}
        self.env.pop("XDG_CONFIG_HOME", None)
        for k in [k for k in self.env if k.startswith("HIROBA_") and k != "HIROBA_HEALTH_WAIT"]:
            del self.env[k]
        # A repository with one release: the server folder is just enough to deploy.
        work = self.home.parent / (self.home.name + "-work")
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        (work / SUB / "container").mkdir(parents=True)
        (work / SUB / "container" / "compose.yml").write_text("services: {}\n")
        (work / SUB / "serve.py").write_text("# hub\n")
        self.git(work, "init", "-q", "-b", "main")
        self.git(work, "add", "-A")
        self.git(work, "commit", "-q", "-m", "hiroba 0.1.0: first")
        self.git(work, "tag", "v0.1.0")
        self.sha = self.git(work, "rev-parse", "HEAD")
        self.origin = work.parent / (work.name + "-origin.git")
        self.addCleanup(shutil.rmtree, self.origin, ignore_errors=True)
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(self.origin)], check=True, env=self.env)
        self.port = self.serve_health()
        self.units = self.home / ".config" / "systemd" / "user"
        self.cfgdir = self.home / ".config" / "hiroba-updater"

    def git(self, cwd, *a):
        return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True, env=self.env).stdout.strip()

    def serve_health(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(h):
                h.send_response(200)
                h.end_headers()

            def log_message(h, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def install(self, *args, expect=0):
        r = subprocess.run(["bash", str(SERVER / "install.sh"), *args], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, expect, r.stdout + r.stderr)
        return r

    def container(self, *args, **kw):
        return self.install("--container", *args, **kw)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def tree(self, *skip):
        out = {}
        for p in sorted(self.home.rglob("*")):
            rel = p.relative_to(self.home).as_posix()
            if any(rel.startswith(s) for s in skip):
                continue
            st = p.lstat()
            out[rel] = (st.st_mode, p.read_bytes() if p.is_file() and not p.is_symlink() else (os.readlink(p) if p.is_symlink() else None))
        return out

    def create_default(self, *extra):
        return self.container("--port", str(self.port), "--src-url", str(self.origin), *extra)

    def create_dev(self, name="dev", port=None, *extra, **kw):
        return self.container("--name", name, "--port", str(port or self.port), "--dev", "--src-url", str(self.origin), *extra, **kw)

    def cfg(self, name="default"):
        return json.loads((self.cfgdir / f"{name}.json").read_text())

    # -- create
    def test_branch_prefix_is_validated_and_never_empty(self):
        for bad in ("", "dev", "/", "dev//", "a b/", "../", "-x/", "a/b/", "x" * 32 + "/"):
            r = self.container("--name", "bp", "--port", str(self.port + 5), "--src-url", str(self.origin), f"--branch-prefix={bad}", expect=1)
            self.assertIn("branch_prefix", r.stdout + r.stderr, repr(bad))
            self.assertFalse((self.cfgdir / "bp.json").exists(), repr(bad))
        self.assertEqual(self.calls(), [])  # nothing ran
        self.create_default("--branch-prefix", "next/")
        self.assertEqual(self.cfg()["branch_prefix"], "next/")
        # An existing hub: --branch-prefix isn't a key that can be rewritten with --allow-channels.
        self.container("--allow-channels", "main", "--branch-prefix", "x/", expect=1)
        self.assertEqual(self.cfg()["branch_prefix"], "next/")

    def test_create_writes_everything_the_design_names(self):
        r = self.create_default()
        h = self.home
        cfg = self.cfg()
        self.assertEqual(oct((self.cfgdir).stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct((self.cfgdir / "default.json").stat().st_mode & 0o777), "0o600")
        self.assertEqual(cfg, {"name": "default", "dev": False, "port": self.port, "src": f"{h}/hiroba-src", "deploy": f"{h}/hiroba-server",
                               "data": f"{h}/drafts", "config_dir": f"{h}/.config/hiroba", "project": "container", "container": "hiroba",
                               "image": "hiroba:latest", "test_image": "hiroba-test", "allow_channels": ["releases", "main", "branch"],
                               "min_base": "", "copy_from": "", "supplies_updater": True, "git_ssh_command": "",
                               "state": f"{h}/.local/state/hiroba-updater/default", "allow_compose_changes": False,
                               "branch_prefix": "dev/"})
        self.assertEqual((h / "hiroba-server" / ".deployed").read_text().strip(), self.sha)
        self.assertEqual((h / "hiroba-server" / "container" / "compose.yml").read_text(), "services: {}\n")
        env = (h / "hiroba-server" / "container" / ".env")
        self.assertEqual(oct(env.stat().st_mode & 0o777), "0o600")
        self.assertIn(f"HIROBA_DATA={h}/drafts\n", env.read_text())
        self.assertIn(f"HIROBA_UID={os.getuid()}\n", env.read_text())
        self.assertNotIn("HIROBA_DEV", env.read_text())
        self.assertEqual(json.loads((h / ".config" / "hiroba" / "config.json").read_text()), {"port": self.port})
        self.assertEqual(oct((h / ".config" / "hiroba" / "config.json").stat().st_mode & 0o777), "0o600")
        self.assertEqual(json.loads((h / ".local/state/hiroba-updater/default/channel.json").read_text())["channel"], "releases")
        share = h / ".local" / "share" / "hiroba-updater"
        self.assertEqual((share / "updater.py").read_bytes(), (SERVER / "updater" / "updater.py").read_bytes())
        self.assertEqual(oct((share / "updater.py").stat().st_mode & 0o777), "0o755")
        self.assertEqual((share / "updater.version").read_text(), json.loads((SERVER / "version.json").read_text())["version"] + "\n")
        path = (self.units / "hiroba-updater.path").read_text()
        svc = (self.units / "hiroba-updater.service").read_text()
        self.assertIn("PathExists=%h/drafts/.review/update/request.json\nUnit=hiroba-updater.service\n", path)
        self.assertIn("ExecStart=/usr/bin/python3 %h/.local/share/hiroba-updater/updater.py --hub default\n", svc)
        for text in (path, svc):
            self.assertNotIn("Environment", text)  # the units carry no settings
        calls = self.calls()
        self.assertIn("systemctl --user daemon-reload", calls)
        self.assertIn("systemctl --user enable --now hiroba-updater.path", calls)
        self.assertIn("loginctl enable-linger pi", calls)
        self.assertTrue(any(c.startswith("docker compose -p container -f container/compose.yml up -d --build") for c in calls), calls)
        st = json.loads((h / "drafts" / ".review" / "update" / "status.json").read_text())
        self.assertEqual((st["hub"], st["channel"], st["running"]["sha"]), ("default", "releases", self.sha))
        self.assertIn("done: hub default", r.stdout)

    def test_run_tests_follows_the_dev_flag_and_is_written_only_when_it_differs(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("hubctl_under_test", ROOT / "skills/hiroba/server/updater/hubctl.py")
        H = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(H)
        h = self.home
        for dev in (False, True):
            raw = json.loads(H.config_text({**H.U.validate_config({"name": "x", "port": 4000, "dev": dev}, "x", h)}))
            self.assertNotIn("run_tests", raw)  # an older updater refuses unknown keys: the default isn't written
            self.assertEqual(H.U.validate_config(raw, "x", h)["run_tests"], not dev)
            raw = json.loads(H.config_text(H.U.validate_config({"name": "x", "port": 4000, "dev": dev, "run_tests": dev}, "x", h)))
            self.assertIs(raw["run_tests"], dev)  # a choice that differs is kept
        with self.assertRaises(H.U.ConfigError):
            H.U.validate_config({"name": "x", "port": 4000, "run_tests": "yes"}, "x", h)

    def test_a_named_dev_hub_is_derived_from_its_name(self):
        self.create_default()
        prod = self.home / "drafts"
        other = self.serve_health()
        self.create_dev("dev", other, "--copy-from", str(prod))
        h = self.home
        cfg = self.cfg("dev")
        self.assertEqual((cfg["project"], cfg["container"], cfg["image"], cfg["test_image"]), ("hiroba-dev",) * 2 + ("hiroba-dev:latest", "hiroba-dev-test"))
        self.assertEqual((cfg["src"], cfg["deploy"], cfg["data"], cfg["config_dir"]), (f"{h}/hiroba-dev-src", f"{h}/hiroba-dev-server",
                                                                                      f"{h}/drafts-dev", f"{h}/.config/hiroba-dev"))
        self.assertEqual((cfg["dev"], cfg["supplies_updater"], cfg["copy_from"], cfg["port"]), (True, False, str(prod), other))
        # run_tests follows the dev flag and is only written when it differs, so an older updater still reads the file.
        self.assertNotIn("run_tests", cfg)
        self.assertNotIn("run_tests", self.cfg())
        # The dev flag is the only difference: the same channels, and the same start on Releases.
        self.assertEqual(json.loads((h / ".local/state/hiroba-updater/dev/channel.json").read_text())["channel"], "releases")
        self.assertEqual(cfg["allow_channels"], self.cfg()["allow_channels"])
        self.assertEqual(cfg["allow_channels"], ["releases", "main", "branch"])
        self.assertEqual(cfg["branch_prefix"], self.cfg()["branch_prefix"])
        self.assertIn("HIROBA_DEV=1\n", (h / "hiroba-dev-server" / "container" / ".env").read_text())
        self.assertEqual(json.loads((h / ".config" / "hiroba-dev" / "config.json").read_text()), {"port": other, "dev": True})
        self.assertIn("PathExists=%h/drafts-dev/.review/update/request.json\nUnit=hiroba-dev-updater.service", (self.units / "hiroba-dev-updater.path").read_text())
        self.assertIn("updater.py --hub dev\n", (self.units / "hiroba-dev-updater.service").read_text())
        # the default hub is untouched by it
        self.assertEqual(self.cfg()["project"], "container")

    def test_channel_options_apply_to_a_new_hub(self):
        self.create_default("--allow-channels", "main", "--channel", "main")
        self.assertEqual(self.cfg()["allow_channels"], ["releases", "main"])  # releases is always in
        self.assertEqual(json.loads((self.home / ".local/state/hiroba-updater/default/channel.json").read_text())["channel"], "main")
        self.container("--allow-channels", "releases,main,branch")  # an existing hub: only that key changes
        before = self.cfg()
        self.assertEqual(before["allow_channels"], ["releases", "main", "branch"])
        self.container("--allow-channels", "releases")
        after = self.cfg()
        self.assertEqual({k: v for k, v in after.items() if k != "allow_channels"}, {k: v for k, v in before.items() if k != "allow_channels"})
        self.assertEqual(oct((self.cfgdir / "default.json").stat().st_mode & 0o777), "0o600")
        self.container("--allow-channels", "releases,nightly", expect=1)
        self.container("--allow-channels", "main", "--port", "9", expect=1)
        self.container("--name", "nope", "--allow-channels", "main", "--src-url", "/x", expect=1)

    def test_a_bad_option_is_refused_before_anything_is_written(self):
        h = self.home
        bad = [["--name", "default", "--port", "8791"], ["--name", "test", "--port", "8791"], ["--name", "updater", "--port", "8791"],
               ["--name", "x-test", "--port", "8791"], ["--name", "Dev", "--port", "8791"], ["--name", "a_b", "--port", "8791"],
               ["--name", "-x", "--port", "8791"], ["--name", "a" * 22, "--port", "8791"], ["--name", "../x", "--port", "8791"],
               ["--name", "x y", "--port", "8791"], ["--name", "x", "--port", "8791", "--copy-from", str(h / "drafts")],  # not --dev
               ["--name", "x"],  # a named hub needs its port
               ["--name", "x", "--port", "0"], ["--name", "x", "--port", "70000"], ["--port", "8790", "--channel", "nightly"],
               ["--port", "8790", "--allow-channels", "main", "--channel", "branch"]]
        for args in bad:
            r = subprocess.run(["bash", str(SERVER / "install.sh"), "--container", *args, "--src-url", str(self.origin)], env=self.env,
                               capture_output=True, text=True, timeout=60)
            self.assertIn(r.returncode, (1, 2), args)
            self.assertFalse(self.cfgdir.exists(), (args, r.stdout))
        for url in ("--upload-pack=touch /tmp/x", "ext::sh -c id", "file:///etc", "x y", "-c", "http://example.com/r.git", "https://a/$(id)", ""):
            r = subprocess.run(["bash", str(SERVER / "install.sh"), "--container", "--port", "8790", "--src-url", url], env=self.env,
                               capture_output=True, text=True, timeout=60)
            self.assertIn(r.returncode, (1, 2), url)
        self.assertFalse(self.cfgdir.exists())
        self.assertFalse((h / "hiroba-src").exists())
        self.assertEqual(self.calls(), [])

    def test_a_second_hub_cannot_share_a_port_or_overwrite_what_exists(self):
        self.create_default()
        r = self.container("--name", "dev", "--port", str(self.port), "--dev", "--src-url", str(self.origin), expect=1)
        self.assertIn("port", r.stderr)
        self.assertFalse((self.home / "hiroba-dev-src").exists())
        self.container("--port", str(self.port), "--src-url", str(self.origin), expect=1)  # the default hub again
        (self.home / "hiroba-dev-server").mkdir()
        self.container("--name", "dev", "--port", str(self.port + 1 if self.port < 65000 else 3000), "--src-url", str(self.origin), expect=1)
        shutil.rmtree(self.home / "hiroba-dev-server")
        (self.home / "drafts-dev").mkdir()
        (self.home / "drafts-dev" / "mine.md").write_text("x")
        self.container("--name", "dev", "--port", "4999", "--src-url", str(self.origin), expect=1)  # not empty
        self.assertFalse((self.cfgdir / "dev.json").exists())

    def test_copy_from_must_be_a_folder_and_stay_inside_home(self):
        self.container("--name", "dev", "--port", "4999", "--dev", "--copy-from", str(self.home / "missing"), "--src-url", str(self.origin), expect=1)
        self.container("--name", "dev", "--port", "4999", "--dev", "--copy-from", "/etc", "--src-url", str(self.origin), expect=1)
        self.container("--name", "dev", "--port", "4999", "--dev", "--copy-from", str(self.home), "--src-url", str(self.origin), expect=1)
        self.assertFalse((self.cfgdir / "dev.json").exists())

    def test_a_repository_without_a_release_is_refused(self):
        work = self.home.parent / (self.home.name + "-norel")
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        (work / SUB).mkdir(parents=True)
        (work / SUB / "serve.py").write_text("x")
        self.git(work, "init", "-q", "-b", "main")
        self.git(work, "add", "-A")
        self.git(work, "commit", "-q", "-m", "x")
        r = self.container("--port", str(self.port), "--src-url", str(work), expect=1)
        self.assertIn("no release", r.stderr)
        self.assertEqual([c for c in self.calls() if c.startswith("docker")], [])

    # -- dry run
    def test_dry_run_prints_the_plan_and_changes_nothing(self):
        before = self.tree()
        dry = self.create_default("--dry-run").stdout.splitlines()
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), [])
        self.assertTrue(dry and all(l.startswith(("[dry-run] ", "    |")) for l in dry), dry[:5])
        text = "\n".join(dry)
        self.assertIn(f"write {self.cfgdir}/default.json (mode 600)", text)
        self.assertIn(f'    |   "port": {self.port},', text)
        self.assertIn("run systemctl --user enable --now hiroba-updater.path", text)
        self.assertIn(f"run git clone --quiet -- {self.origin} {self.home}/hiroba-src", text)
        real = self.create_default().stdout.splitlines()
        plan = [l.replace("[dry-run] ", "", 1) for l in dry]
        self.assertEqual([l for l in real if not l.startswith(("done:", "deployed "))], [l for l in plan])

    def test_dry_run_of_every_other_mode_changes_nothing_either(self):
        self.create_default()
        self.create_dev("dev", self.serve_health())
        self.log.unlink()
        before = self.tree()
        for args in (["--remove", "--yes"], ["--name", "dev", "--remove", "--purge-data"], ["--name", "dev", "--allow-channels", "releases"],
                     ["--adopt"], ["--unadopt"], ["--name", "dev", "--unadopt"], ["--key-units"], ["--name", "dev", "--key-units"]):
            self.container(*args, "--dry-run", expect=1 if args[-1] in ("--adopt", "--unadopt") else 0)
        self.install("--updater-rollback", "--dry-run", expect=1)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), [])

    # -- the key socket (design 8.4, decision 16.4 b): no key file anywhere

    def key_units(self, name="default"):
        base = "hiroba-key" if name == "default" else f"hiroba-{name}-key"
        return (self.units / f"{base}.socket").read_text(), (self.units / f"{base}@.service").read_text()

    def test_create_puts_the_key_socket_hiroba_key_and_its_link_in_place(self):
        self.create_default()
        self.create_dev("dev", self.serve_health())
        h = self.home
        sock, svc = self.key_units()
        self.assertIn(f"ListenStream={h}/.config/hiroba/key/mk.sock\nSocketMode=0600\nDirectoryMode=0700\nAccept=yes\n", sock)
        self.assertIn("StandardInput=socket\nStandardOutput=socket\n", svc)
        self.assertIn("keyctl search @u user hiroba:mk:default", svc)
        self.assertIn(f"c={h}/.config/hiroba-updater/default.mk.cred;", svc)
        self.assertFalse([l for l in svc.splitlines() if l.startswith("KeyringMode")])  # private: keyctl gets EACCES
        self.assertEqual(oct((h / ".config" / "hiroba" / "key").stat().st_mode & 0o777), "0o700")
        # Each hub its own folder, key name and units: the dev hub never reaches the real hub's key.
        dsock, dsvc = self.key_units("dev")
        self.assertIn(f"ListenStream={h}/.config/hiroba-dev/key/mk.sock\n", dsock)
        self.assertIn("hiroba:mk:dev", dsvc)
        self.assertNotIn("hiroba:mk:default", dsvc)
        self.assertNotIn("default.mk.cred", dsvc)
        share = h / ".local" / "share" / "hiroba-updater"
        self.assertEqual((share / "hiroba-key").read_bytes(), (SERVER / "updater" / "hiroba_key.py").read_bytes())
        self.assertEqual(oct((share / "hiroba-key").stat().st_mode & 0o777), "0o755")
        self.assertEqual(os.readlink(h / ".local" / "bin" / "hiroba-key"), str(share / "hiroba-key"))
        calls = self.calls()
        self.assertIn("systemctl --user enable --now hiroba-key.socket", calls)
        self.assertIn("systemctl --user enable --now hiroba-dev-key.socket", calls)
        # No key file was made anywhere: only units, the script and its link name the key.
        self.assertFalse([p for p in h.rglob("*") if p.name in ("mk", "mk.key", "master.key")])
        # The hub's container mounts its config folder read-only at /config: compose.yml needs no new mount.
        self.assertNotIn("hiroba-key", (SERVER / "container" / "compose.yml").read_text())

    def test_key_units_on_a_hub_that_exists_and_remove_takes_them_away(self):
        self.create_default()
        for p in self.units.glob("hiroba-key*"):
            p.unlink()
        self.log.unlink()
        r = self.container("--key-units")
        self.assertIn("hiroba-key unlock", r.stdout)
        self.assertTrue((self.units / "hiroba-key.socket").is_file())
        self.assertIn("systemctl --user enable --now hiroba-key.socket", self.calls())
        self.container("--name", "nope", "--key-units", expect=1)
        self.container("--key-units", "--remove", expect=2)
        # A removed hub leaves no master key behind: its TPM credential goes, and its key leaves the user keyring.
        cred = self.cfgdir / "default.mk.cred"
        cred.write_bytes(b"sealed")
        (self.cfgdir / "dev.mk.cred").write_bytes(b"another hub's")
        held = self.bin / "held"
        held.touch()
        (self.bin / "keyctl").write_text(f'#!/bin/sh\necho "keyctl $*" >> "$FAKE_LOG"\ncase "$1" in\n'
                                         f' search) [ "$4" = hiroba:mk:default ] && [ -f {held} ] && echo 55 || exit 1 ;;\n'
                                         f' unlink) rm -f {held} ;;\nesac\nexit 0\n')
        (self.bin / "keyctl").chmod(0o755)
        r = self.container("--remove", "--yes")
        self.assertFalse((self.units / "hiroba-key.socket").exists())
        self.assertFalse((self.units / "hiroba-key@.service").exists())
        self.assertIn("systemctl --user disable --now hiroba-key.socket", self.calls())
        self.assertFalse(cred.exists())
        self.assertTrue((self.cfgdir / "dev.mk.cred").exists())
        self.assertIn(f"remove {cred}", r.stdout)
        self.assertIn("keyctl revoke 55", self.calls())
        self.assertIn("keyctl unlink 55 @u", self.calls())
        self.assertIn("hiroba:mk:default is out of your user keyring", r.stdout)
        self.assertFalse(held.exists())

    def test_the_key_service_script_serves_the_keyring_or_the_credential_never_both(self):
        """The service's sh line, run with a fake keyctl and systemd-creds: what one connection would receive."""
        self.create_default()
        svc = self.key_units()[1]
        line = next(l for l in svc.splitlines() if l.startswith("ExecStart=/bin/sh -c '"))
        script = line[len("ExecStart=/bin/sh -c '"):-1].replace("$$", "$")  # systemd's $$ is a literal $
        self.assertNotIn("'", script)
        fake = self.home.parent / (self.home.name + "-kbin")
        fake.mkdir()
        self.addCleanup(shutil.rmtree, fake, ignore_errors=True)
        (fake / "keyctl").write_text('#!/bin/sh\ncase "$1" in\n search) [ -f "$KEYDIR/key" ] && echo 42 || { echo "not found" >&2; exit 1; } ;;\n'
                                     ' pipe) [ "$2" = 42 ] && [ ! -f "$KEYDIR/broken" ] && cat "$KEYDIR/key" || exit 1 ;;\nesac\n')
        (fake / "systemd-creds").write_text('#!/bin/sh\n[ -f "$KEYDIR/tpm-ok" ] && printf TPMKEY || exit 1\n')
        for f in ("keyctl", "systemd-creds"):
            (fake / f).chmod(0o755)
        kd = self.home / "k"
        kd.mkdir()
        cred = self.cfgdir / "default.mk.cred"

        def serve():
            env = {"PATH": f"{fake}:/usr/bin:/bin", "KEYDIR": str(kd)}
            return subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True, timeout=10).stdout

        self.assertEqual(serve(), b"")  # no key: nothing (the hub stays locked)
        (kd / "key").write_bytes(b"K" * 32)
        self.assertEqual(serve(), b"K" * 32)
        (kd / "broken").touch()  # the key is there but can't be read: said on the socket, never 0 bytes
        self.assertTrue(serve().startswith(b"error: keyctl pipe failed"))
        (kd / "broken").unlink()
        cred.write_bytes(b"sealed")  # a TPM credential: it is served, never the keyring
        (kd / "tpm-ok").touch()
        self.assertEqual(serve(), b"TPMKEY")
        (kd / "tpm-ok").unlink()
        self.assertEqual(serve(), b"error: the TPM credential did not decrypt\n")  # no fallback to the keyring's key

    def hiroba_key(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("hiroba_key_under_test", SERVER / "updater" / "hiroba_key.py")
        K = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(K)
        return K

    def test_hiroba_key_unlock_derives_in_a_sealed_container_and_checks_the_socket(self):
        import io
        import socket as so
        K = self.hiroba_key()
        d = Path(tempfile.mkdtemp(dir="/tmp"))  # a short path: unix socket names are limited
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        cfg = {"name": "default", "data": str(d / "drafts"), "config_dir": str(d / "cfg"), "image": "hiroba:latest",
               "container": "hiroba"}
        (d / "drafts" / ".review").mkdir(parents=True)
        mk, calls, served = os.urandom(32), [], [b""]
        running = "sha256:" + "a" * 64  # the image the hub's container runs; the tag already names a newer build
        images = {"container": running, "image": "sha256:" + "b" * 64}

        def fake(argv, input=None, capture_output=True, timeout=None):
            calls.append((argv, input))
            if argv[:2] == ["docker", "inspect"] or argv[:3] == ["docker", "image", "inspect"]:
                got = images["container" if argv[1] == "inspect" else "image"]
                return subprocess.CompletedProcess(argv, 0 if got else 1, (got + "\n").encode() if got else b"", b"" if got else b"No such object\n")
            if argv[0] == "docker":
                ok = input == b"the passphrase\n"
                return subprocess.CompletedProcess(argv, 0 if ok else 1, mk if ok else b"", b"" if ok else b"derive: that opens no slot of keys.json\n")
            if argv[:2] == ["keyctl", "padd"]:
                served[0] = input
                return subprocess.CompletedProcess(argv, 0, b"123\n", b"")
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        K.RUN = fake
        K.ask_secret = lambda prompt, stdin=None: "the passphrase"
        out = io.StringIO()
        with self.assertRaises(K.Fail):  # no keys.json: nothing to derive from
            K.cmd_unlock(cfg, d, out)
        (d / "drafts" / ".review" / "keys.json").write_text("{}")
        (d / "cfg" / "key").mkdir(parents=True)
        srv = so.socket(so.AF_UNIX, so.SOCK_STREAM)
        srv.bind(str(d / "cfg" / "key" / "mk.sock"))
        srv.listen(4)
        self.addCleanup(srv.close)

        def loop():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                with c:
                    c.sendall(served[0])
        threading.Thread(target=loop, daemon=True).start()
        self.assertEqual(K.cmd_unlock(cfg, d, out), 0, out.getvalue())
        self.assertIn("The hub's socket serves: this key.", out.getvalue())
        docker = next(a for a, _ in calls if a[:2] == ["docker", "run"])
        # The key comes out on the container's stdout: no log driver may keep a copy (json-file on the SD card, or
        # journald), and the passphrase goes only to an image already here, never to one a registry hands out.
        self.assertEqual(docker[:16], ["docker", "run", "--rm", "-i", "--log-driver", "none", "--pull", "never", "--network", "none",
                                       "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user"])
        self.assertIn(f"{d}/drafts/.review/keys.json:/keys.json:ro", docker)
        self.assertEqual(docker[-4:], [running, "/app/refcrypt.py", "derive", "/keys.json"])  # the running hub's image, by id
        self.assertIn(["docker", "inspect", "--type", "container", "--format", "{{.Image}}", "hiroba"], [a for a, _ in calls])
        self.assertIn(["keyctl", "padd", "user", "hiroba:mk:default", "@u"], [a for a, _ in calls])
        self.assertIn(["keyctl", "setperm", "123", "0x3f030000"], [a for a, _ in calls])
        for argv, _ in calls:  # neither the passphrase nor the key in an argument list
            self.assertNotIn("the passphrase", " ".join(argv))
            self.assertNotIn(mk.hex(), " ".join(argv))
        self.assertNotIn(mk.hex(), out.getvalue())
        # The socket serves something else (a TPM credential with an old key, say): unlock says so and fails.
        served_wrong = os.urandom(32)
        K.RUN = lambda argv, input=None, **kw: (subprocess.CompletedProcess(argv, 0, b"123\n", b"") if argv[:2] == ["keyctl", "padd"]
                                               else fake(argv, input))
        served[0] = served_wrong
        out = io.StringIO()
        self.assertEqual(K.cmd_unlock(cfg, d, out), 1)
        self.assertIn("ANOTHER key", out.getvalue())
        # A wrong passphrase: nothing reaches the keyring.
        K.RUN = fake
        K.ask_secret = lambda prompt, stdin=None: "wrong"
        calls.clear()
        with self.assertRaises(K.Fail) as cm:
            K.cmd_unlock(cfg, d, io.StringIO())
        self.assertIn("opens no slot", str(cm.exception))
        self.assertNotIn("padd", " ".join(" ".join(a) for a, _ in calls))
        # The container is stopped: the image its tag names here, by id. Neither there: nothing runs, nothing pulled.
        K.ask_secret = lambda prompt, stdin=None: "the passphrase"
        images["container"] = ""
        calls.clear()
        served[0] = b""
        K.cmd_unlock(cfg, d, io.StringIO())
        self.assertEqual(next(a for a, _ in calls if a[:2] == ["docker", "run"])[-4], "sha256:" + "b" * 64)
        images["image"] = ""
        calls.clear()
        with self.assertRaises(K.Fail) as cm:
            K.cmd_unlock(cfg, d, io.StringIO())
        self.assertIn("start the hub first", str(cm.exception))
        self.assertFalse([a for a, _ in calls if a[:2] == ["docker", "run"]])
        # keyctl setperm failing is said, and the socket check still decides.
        images["container"] = running
        K.RUN = lambda argv, input=None, **kw: (subprocess.CompletedProcess(argv, 1, b"", b"Permission denied\n")
                                               if argv[:2] == ["keyctl", "setperm"] else fake(argv, input))
        out = io.StringIO()
        self.assertEqual(K.cmd_unlock(cfg, d, out), 0, out.getvalue())
        self.assertIn("warning: keyctl setperm failed (Permission denied)", out.getvalue())

    def test_hiroba_key_lock_takes_the_key_out_and_status_never_prints_it(self):
        import io
        K = self.hiroba_key()
        calls, have = [], [True]

        def fake(argv, input=None, capture_output=True, timeout=None):
            calls.append(argv)
            if argv[:2] == ["keyctl", "search"]:
                return subprocess.CompletedProcess(argv, 0 if have[0] else 1, b"77\n" if have[0] else b"", b"")
            if argv[:2] == ["keyctl", "unlink"]:
                have[0] = False
            return subprocess.CompletedProcess(argv, 0, b"active\n", b"")
        K.RUN = fake
        d = Path(tempfile.mkdtemp(dir="/tmp"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        cfg = {"name": "dev", "data": str(d), "config_dir": str(d / "cfg"), "image": "x", "container": "x"}
        out = io.StringIO()
        K.cmd_status(cfg, d, out)
        self.assertIn("keyring: hiroba:mk:dev is there", out.getvalue())
        self.assertIn("socket unit hiroba-dev-key.socket: active", out.getvalue())
        self.assertIn("unreachable", out.getvalue())
        # A TPM credential serves the key whatever the keyring holds: lock refuses, says what to run, changes nothing.
        cred = d / "dev.mk.cred"
        cred.write_bytes(b"sealed")
        calls.clear()
        with self.assertRaises(K.Fail) as cm:
            K.cmd_lock(cfg, d, out)
        self.assertIn(f"not locked: the TPM credential {cred} keeps serving the key", str(cm.exception))
        self.assertIn("hiroba-key tpm-remove --hub dev first, then hiroba-key lock --hub dev", str(cm.exception))
        self.assertEqual(calls, [])
        self.assertTrue(cred.exists())
        self.assertEqual(K.cmd_tpm_remove(cfg, d, io.StringIO()), 0)
        self.assertEqual(K.cmd_lock(cfg, d, out), 0)
        self.assertIn(["keyctl", "revoke", "77"], calls)
        self.assertIn(["keyctl", "unlink", "77", "@u"], calls)
        self.assertEqual(K.cmd_lock(cfg, d, io.StringIO()), 0)  # nothing left: says so
        self.assertNotIn("pipe", " ".join(" ".join(a) for a in calls))  # status and lock never read the key out
        sw = d / "swaps"
        sw.write_text("Filename Type Size Used Priority\n/dev/zram0 partition 1 0 5\n/swapfile file 9 0 -2\n")
        self.assertEqual(K.disk_swap(str(sw)), ["/swapfile"])

    # -- remove
    def test_remove_deletes_only_what_the_config_lists_and_keeps_the_cards(self):
        self.create_default()
        other = self.serve_health()
        self.create_dev("dev", other)
        (self.home / "drafts-dev" / "card.md").write_text("cards")
        (self.home / "precious").mkdir()
        (self.home / "precious" / "f").write_text("keep")
        self.log.unlink()
        self.container("--name", "dev", "--remove")
        h = self.home
        for gone in ("hiroba-dev-server", "hiroba-dev-src", ".config/hiroba-dev", ".local/state/hiroba-updater/dev",
                     ".config/hiroba-updater/dev.json", ".config/systemd/user/hiroba-dev-updater.path", ".config/systemd/user/hiroba-dev-updater.service"):
            self.assertFalse((h / gone).exists(), gone)
        self.assertEqual((h / "drafts-dev" / "card.md").read_text(), "cards")  # data stays without --purge-data
        for kept in ("hiroba-server", "hiroba-src", "drafts", ".config/hiroba", ".config/hiroba-updater/default.json", "precious/f",
                     ".config/systemd/user/hiroba-updater.path"):
            self.assertTrue((h / kept).exists(), kept)
        calls = self.calls()
        self.assertIn("systemctl --user disable --now hiroba-dev-updater.path", calls)
        self.assertIn("docker compose -p hiroba-dev -f container/compose.yml down", calls)
        self.assertIn("docker rmi hiroba-dev:latest hiroba-dev-test", calls)
        self.assertFalse([c for c in calls if "hiroba-updater" in c and "dev" not in c])
        self.container("--name", "dev", "--remove", expect=1)  # gone
        self.create_dev("dev", other, expect=1)  # the kept cards are not written over
        shutil.rmtree(h / "drafts-dev")
        self.create_dev("dev", other)
        self.container("--name", "dev", "--remove", "--purge-data")
        self.assertFalse((h / "drafts-dev").exists())
        self.assertTrue((h / "drafts" / ".review").exists())

    def test_removing_the_default_hub_needs_yes(self):
        self.create_default()
        r = self.container("--remove", expect=1)
        self.assertIn("--yes", r.stderr)
        self.assertTrue((self.home / "hiroba-server").exists())
        self.container("--remove", "--yes")
        self.assertFalse((self.home / "hiroba-server").exists())
        self.assertTrue((self.home / "drafts").exists())

    def test_remove_refuses_a_config_that_points_outside_or_through_a_link(self):
        self.create_default()
        self.create_dev("dev", self.serve_health())
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        (out / "mine").write_text("not yours")
        f = self.cfgdir / "dev.json"
        good = f.read_text()
        for key, value in (("deploy", str(out)), ("src", "/etc"), ("config_dir", str(self.home)), ("state", str(self.home / ".config")),
                           ("src", str(self.cfgdir)), ("deploy", f"{self.home}/../x")):
            raw = json.loads(good)
            raw[key] = value
            f.write_text(json.dumps(raw))
            self.container("--name", "dev", "--remove", expect=1)
        (self.home / "linked").symlink_to(out)
        raw = json.loads(good)
        raw["src"] = str(self.home / "linked" / "x")
        f.write_text(json.dumps(raw))
        self.container("--name", "dev", "--remove", expect=1)
        self.assertEqual((out / "mine").read_text(), "not yours")
        self.assertTrue((self.home / "hiroba-dev-server").exists())
        # a config whose folders overlap another hub's is not removed either
        raw = json.loads(good)
        raw["src"] = f"{self.home}/hiroba-src"
        f.write_text(json.dumps(raw))
        self.container("--name", "dev", "--remove", expect=1)
        self.assertTrue((self.home / "hiroba-src").exists())

    def test_remove_waits_for_a_running_update(self):
        self.create_default()
        self.create_dev("dev", self.serve_health())
        lockfile = self.home / ".local/state/hiroba-updater/dev/lock"
        lockfile.write_text("")
        fd = os.open(lockfile, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)
        r = self.container("--name", "dev", "--remove", expect=1)
        self.assertIn("update is running", r.stderr)
        self.assertTrue((self.home / "hiroba-dev-server").exists())

    # -- adopt and unadopt: jerry's two hubs, hand-made
    def hand_made(self):
        h, u = self.home, self.units
        u.mkdir(parents=True)
        shipped = SERVER / "updater"
        shutil.copy2(shipped / "hiroba-updater.path", u / "hiroba-updater.path")
        shutil.copy2(shipped / "hiroba-updater.service", u / "hiroba-updater.service")
        (u / "hiroba-updater.service.d").mkdir()
        (u / "hiroba-updater.service.d" / "src.conf").write_text(
            '[Service]\nEnvironment=HIROBA_SRC=%h/hiroba-src\nEnvironment="GIT_SSH_COMMAND=ssh -i %h/.ssh/hiroba_deploy -o IdentitiesOnly=yes"\n')
        (h / "hiroba-server" / "container").mkdir(parents=True)
        (h / "hiroba-server" / "container" / ".env").write_text("HIROBA_UID=1000\nHIROBA_GID=1003\n")
        (h / "hiroba-server" / ".deployed").write_text(self.sha + "\n")
        (h / "drafts" / ".review").mkdir(parents=True)
        (h / ".cache" / "hiroba-updater").mkdir(parents=True)
        (h / ".cache" / "hiroba-updater" / "lock").write_text("")
        (h / ".cache" / "hiroba-updater" / "branch.json").write_text("{}")
        (u / "hiroba-dev-updater.path").write_text(
            "[Unit]\nDescription=dev\n[Path]\nPathExists=%h/drafts-dev/.review/update/request.json\nUnit=hiroba-dev-updater.service\n"
            "[Install]\nWantedBy=default.target\n")
        (u / "hiroba-dev-updater.service").write_text(
            "[Unit]\nDescription=dev\n[Service]\nType=oneshot\nExecStartPre=/bin/mkdir -p %h/.cache\n"
            "ExecStartPre=/bin/cp %h/hiroba-server/updater/updater.py %h/.cache/hiroba-dev-updater.py\n"
            "ExecStart=/usr/bin/python3 %h/.cache/hiroba-dev-updater.py\n"
            "Environment=HIROBA_SRC=%h/hiroba-dev-src HIROBA_DEPLOY=%h/hiroba-dev-server HIROBA_DATA=%h/drafts-dev\n"
            f"Environment=HIROBA_TRACK=branch HIROBA_HEALTH=http://127.0.0.1:{self.port + 1}/login HIROBA_COPY_FROM=%h/drafts\n"
            "Environment=HIROBA_MIN_BASE=v0.20.0 HIROBA_UPDATER_STATE=%h/.cache/hiroba-dev-updater HIROBA_TEST_IMAGE=hiroba-dev-test\n"
            "Environment=HIROBA_APPLY_INTERVAL=30\n")
        (h / "hiroba-dev-server" / "container").mkdir(parents=True)
        (h / "hiroba-dev-server" / "container" / ".env").write_text(
            f"COMPOSE_PROJECT_NAME=hiroba-dev\nHIROBA_NAME=hiroba-dev\nHIROBA_IMAGE=hiroba-dev:latest\nHIROBA_DEV=1\n"
            f"HIROBA_DATA={h}/drafts-dev\nHIROBA_CONFIG_DIR={h}/.config/hiroba-dev\nHIROBA_UID=1000\nHIROBA_GID=1003\n")
        (h / "drafts-dev" / ".review").mkdir(parents=True)
        (h / ".cache" / "hiroba-dev-updater").mkdir()
        (h / ".cache" / "hiroba-dev-updater" / "lock").write_text("")

    def test_adopt_reads_the_units_and_env_files_and_runs_no_docker(self):
        self.hand_made()
        h = self.home
        self.container("--adopt")
        cfg = self.cfg()
        self.assertEqual(cfg, {"name": "default", "dev": False, "port": 8790, "src": f"{h}/hiroba-src", "deploy": f"{h}/hiroba-server",
                               "data": f"{h}/drafts", "config_dir": f"{h}/.config/hiroba", "project": "container", "container": "hiroba",
                               "image": "hiroba:latest", "test_image": "hiroba-test", "allow_channels": ["releases", "main", "branch"], "min_base": "",
                               "copy_from": "", "supplies_updater": True, "git_ssh_command": "ssh -i %s/.ssh/hiroba_deploy -o IdentitiesOnly=yes" % h,
                               "state": f"{h}/.cache/hiroba-updater", "allow_compose_changes": False, "branch_prefix": "dev/"})
        self.container("--name", "dev", "--adopt")
        dev = self.cfg("dev")
        self.assertEqual(dev, {"name": "dev", "dev": True, "port": self.port + 1, "src": f"{h}/hiroba-dev-src", "deploy": f"{h}/hiroba-dev-server",
                               "data": f"{h}/drafts-dev", "config_dir": f"{h}/.config/hiroba-dev", "project": "hiroba-dev", "container": "hiroba-dev",
                               "image": "hiroba-dev:latest", "test_image": "hiroba-dev-test", "allow_channels": ["releases", "main", "branch"],
                               "min_base": "v0.20.0", "copy_from": f"{h}/drafts", "supplies_updater": False, "git_ssh_command": "",
                               "state": f"{h}/.cache/hiroba-dev-updater", "allow_compose_changes": False, "branch_prefix": "dev/"})
        self.assertEqual(json.loads((h / ".cache/hiroba-dev-updater/channel.json").read_text())["channel"], "branch")
        self.assertEqual(json.loads((h / ".cache/hiroba-updater/channel.json").read_text())["channel"], "releases")
        self.assertEqual((h / ".cache" / "hiroba-updater" / "branch.json").read_text(), "{}")  # the existing state folder is kept
        self.assertEqual([c for c in self.calls() if c.startswith("docker")], [])
        calls = self.calls()
        self.assertIn("systemctl --user daemon-reload", calls)
        self.assertIn("systemctl --user restart hiroba-updater.path", calls)
        self.assertIn("systemctl --user restart hiroba-dev-updater.path", calls)
        self.assertFalse((self.units / "hiroba-updater.service.d").exists())  # the drop-in is gone
        svc = (self.units / "hiroba-updater.service").read_text()
        self.assertIn("updater.py --hub default\n", svc)
        self.assertNotIn("ExecStartPre", svc)
        self.assertIn("PathExists=%h/drafts/.review/update/request.json\n", (self.units / "hiroba-updater.path").read_text())
        backups = sorted(p.name for p in self.cfgdir.glob("backup-*"))
        self.assertEqual(len(backups), 2)
        self.assertTrue(backups[0].endswith("-default") or backups[1].endswith("-default"))
        # the host updater is in place, and a status for the Settings page needs no docker either
        self.assertTrue((h / ".local/share/hiroba-updater/updater.py").is_file())

    def test_adopt_allows_every_channel_and_keeps_the_current_one(self):
        self.hand_made()
        # A real hub whose unit runs Main, and a dev hub whose unit runs Releases: nothing changes at adoption.
        d = self.units / "hiroba-updater.service.d" / "src.conf"
        d.write_text(d.read_text() + "Environment=HIROBA_TRACK=main\n")
        dsvc = self.units / "hiroba-dev-updater.service"
        dsvc.write_text(dsvc.read_text().replace("HIROBA_TRACK=branch", "HIROBA_TRACK=releases"))
        self.container("--adopt")
        self.container("--name", "dev", "--adopt")
        self.assertEqual(self.cfg()["allow_channels"], ["releases", "main", "branch"])
        self.assertEqual(self.cfg("dev")["allow_channels"], ["releases", "main", "branch"])
        self.assertEqual(json.loads((self.home / ".cache/hiroba-updater/channel.json").read_text())["channel"], "main")
        self.assertEqual(json.loads((self.home / ".cache/hiroba-dev-updater/channel.json").read_text())["channel"], "releases")

    def test_unadopt_restores_every_old_file_byte_for_byte(self):
        self.hand_made()
        skip = (".config/hiroba-updater/backup-", ".local")  # the host updater and its folders stay on purpose
        before = self.tree()
        mtimes = {p: p.stat().st_mtime_ns for p in self.units.rglob("*") if p.is_file()}
        self.container("--adopt")
        self.container("--name", "dev", "--adopt")
        self.assertNotEqual(self.tree(*skip), before)
        self.container("--unadopt")
        self.container("--name", "dev", "--unadopt")
        after = self.tree(*skip)
        self.assertEqual({k: v for k, v in after.items() if not k.startswith(".config/hiroba-updater")},
                         {k: v for k, v in before.items() if not k.startswith(".config/hiroba-updater")})
        self.assertEqual(sorted(k for k in after if k.startswith(".config/hiroba-updater")), [".config/hiroba-updater"])  # no host config left
        self.assertEqual({p: p.stat().st_mtime_ns for p in self.units.rglob("*") if p.is_file()}, mtimes)
        calls = self.calls()
        self.assertEqual([c for c in calls if c.startswith("docker")], [])
        # and the old units are adoptable again after an undo
        self.container("--adopt")
        self.assertTrue((self.cfgdir / "default.json").exists())

    def test_unadopt_refuses_a_backup_that_names_a_file_outside_the_unit_folder(self):
        self.hand_made()
        self.container("--adopt")
        backup = sorted(self.cfgdir.glob("backup-*-default"))[-1]
        m = json.loads((backup / "manifest.json").read_text())
        victim = self.home / "victim"
        victim.write_text("mine")
        m["files"].append(str(victim))
        (backup / "manifest.json").write_text(json.dumps(m))
        r = self.container("--unadopt", expect=1)
        self.assertIn("outside the unit folder", r.stderr)
        self.assertEqual(victim.read_text(), "mine")
        self.assertIn("--hub default", (self.units / "hiroba-updater.service").read_text())  # nothing was restored before the refusal
        m["files"] = [f"{self.units}/../../victim"]
        (backup / "manifest.json").write_text(json.dumps(m))
        self.container("--unadopt", expect=1)
        self.assertEqual(victim.read_text(), "mine")

    def test_adopt_dry_run_prints_what_it_would_do_and_touches_nothing(self):
        self.hand_made()
        before = self.tree()
        out = self.container("--adopt", "--dry-run").stdout
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), [])
        self.assertIn(f"[dry-run] write {self.cfgdir}/default.json (mode 600)", out)
        self.assertIn(f"[dry-run] remove {self.units}/hiroba-updater.service.d/src.conf", out)
        self.assertIn("[dry-run] run systemctl --user restart hiroba-updater.path", out)
        self.assertNotIn("docker", out)

    def test_adopt_refuses_what_it_cannot_make_sense_of(self):
        self.hand_made()
        svc = self.units / "hiroba-dev-updater.service"
        good = svc.read_text()
        env = self.home / "hiroba-dev-server" / "container" / ".env"
        good_env = env.read_text()
        cases = {
            "data disagrees": lambda: svc.write_text(good.replace("HIROBA_DATA=%h/drafts-dev", "HIROBA_DATA=%h/elsewhere")),
            "other specifier": lambda: svc.write_text(good.replace("HIROBA_SRC=%h/hiroba-dev-src", "HIROBA_SRC=%t/x")),
            "env var in a path": lambda: svc.write_text(good.replace("HIROBA_SRC=%h/hiroba-dev-src", "HIROBA_SRC=$HOME/x")),
            "path outside home": lambda: svc.write_text(good.replace("HIROBA_SRC=%h/hiroba-dev-src", "HIROBA_SRC=/srv/x")),
            "space in a path": lambda: svc.write_text(good.replace("HIROBA_SRC=%h/hiroba-dev-src", 'HIROBA_SRC="%h/my src"')),
            "odd health url": lambda: svc.write_text(good.replace(f"http://127.0.0.1:{self.port + 1}/login", "http://evil.example/login")),
            "unknown channel": lambda: svc.write_text(good.replace("HIROBA_TRACK=branch", "HIROBA_TRACK=nightly")),
            "unbalanced quote": lambda: svc.write_text(good + 'Environment="A=b\n'),
            "env without a project": lambda: env.write_text(good_env.replace("COMPOSE_PROJECT_NAME=hiroba-dev\n", "")),
            "env names the real hub's project": lambda: env.write_text(good_env.replace("COMPOSE_PROJECT_NAME=hiroba-dev", "COMPOSE_PROJECT_NAME=container")),
        }
        for label, mutate in cases.items():
            svc.write_text(good)
            env.write_text(good_env)
            mutate()
            before = self.tree()
            r = self.container("--name", "dev", "--adopt", expect=1)
            self.assertIn("install.sh:", r.stderr, label)
            self.assertEqual(self.tree(), before, label)
        svc.write_text(good)
        env.write_text(good_env)
        self.container("--name", "dev", "--adopt")  # the unmodified fixture is fine

    def test_adopt_checks_the_new_config_against_the_hubs_already_registered(self):
        self.hand_made()
        self.container("--adopt")
        (self.home / "hiroba-dev-server" / "container" / ".env").write_text(
            (self.home / "hiroba-dev-server" / "container" / ".env").read_text().replace("hiroba-dev:latest", "hiroba:latest"))
        before = self.tree()
        r = self.container("--name", "dev", "--adopt", expect=1)
        self.assertIn("isolated", r.stderr)
        self.assertEqual(self.tree(), before)

    def test_unadopt_waits_for_a_running_update_and_create_refuses_existing_units(self):
        self.hand_made()
        lock = self.home / ".cache" / "hiroba-updater" / "lock"
        # While an update holds the lock, --adopt refuses and changes nothing, not even by calling systemctl.
        fd = os.open(lock, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        before = self.tree()
        r = self.container("--adopt", expect=1)
        os.close(fd)
        self.assertIn("update is running", r.stderr)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), [])
        # Once adopted, --unadopt waits for a running update the same way.
        self.container("--adopt")
        fd = os.open(lock, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)
        before = self.tree()
        r = self.container("--unadopt", expect=1)
        self.assertIn("update is running", r.stderr)
        self.assertEqual(self.tree(), before)
        (self.units / "hiroba-zed-updater.path").write_text("[Path]\n")
        r = self.container("--name", "zed", "--port", "4999", "--src-url", str(self.origin), expect=1)
        self.assertIn("exist already", r.stderr)

    def test_adopt_with_nothing_to_adopt_or_twice(self):
        self.container("--adopt", expect=1)
        self.hand_made()
        self.container("--adopt")
        self.container("--adopt", expect=1)
        self.container("--name", "nobody", "--adopt", expect=1)
        self.container("--name", "nobody", "--unadopt", expect=1)

    # -- the host updater
    def test_the_host_updater_is_never_replaced_by_an_older_tree_and_can_be_rolled_back(self):
        self.create_default()
        share = self.home / ".local/share/hiroba-updater"
        (share / "updater.py").write_text("# promoted\n")
        (share / "updater.version").write_text("9.9.9\n")
        self.create_dev("dev", self.serve_health())
        self.assertEqual((share / "updater.py").read_text(), "# promoted\n")  # a person's install.sh never downgrades it
        (share / "updater.version").write_text("0.0.1\n")
        (share / "updater.py").write_text("# old\n")
        self.container("--name", "dev", "--remove", "--purge-data")
        self.create_dev("dev", self.serve_health())
        self.assertEqual((share / "updater.py").read_bytes(), (SERVER / "updater" / "updater.py").read_bytes())
        self.assertEqual((share / "updater.py.prev").read_text(), "# old\n")
        self.install("--updater-rollback")
        self.assertEqual((share / "updater.py").read_text(), "# old\n")
        self.assertEqual((share / "updater.version").read_text(), "0.0.1\n")
        self.assertEqual((share / "updater.hold").read_text(), json.loads((SERVER / "version.json").read_text())["version"] + "\n")
        shutil.rmtree(self.home / "x", ignore_errors=True)
        (share / "updater.py.prev").unlink()
        self.install("--updater-rollback", expect=1)

    def test_a_dangling_container_flag_is_a_usage_error_and_install_sh_alone_still_dispatches(self):
        r = subprocess.run(["bash", str(SERVER / "install.sh"), "--container", "--bogus"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        r = subprocess.run(["bash", str(SERVER / "install.sh"), "--bogus"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown option", r.stderr)


if __name__ == "__main__":
    unittest.main()
