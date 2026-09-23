from __future__ import annotations

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "install.sh"


@unittest.skipUnless(os.name == "posix" and Path("/bin/sh").exists(), "POSIX installer")
class InstallerTests(unittest.TestCase):
    def _fake_uv(self, root: Path) -> tuple[Path, Path]:
        fake = root / "fake-uv"
        log = root / "uv.log"
        fake.write_text(
            textwrap.dedent(
                """\
                #!/bin/sh
                set -eu
                printf '%s\\n' "$*" >> "$FAKE_UV_LOG"
                printf 'INDEX_ENV=%s|%s|%s|%s|%s|%s|%s|%s\\n' \
                    "${UV_INDEX-<unset>}" "${UV_INDEX_URL-<unset>}" \
                    "${UV_EXTRA_INDEX_URL-<unset>}" "${UV_DEFAULT_INDEX-<unset>}" \
                    "${UV_FIND_LINKS-<unset>}" "${UV_NO_INDEX-<unset>}" \
                    "${UV_INSECURE_HOST-<unset>}" "${UV_CONFIG_FILE-<unset>}" \
                    >> "$FAKE_UV_LOG"
                if [ "$1" = "tool" ] && [ "$2" = "install" ]; then
                    mkdir -p "$UV_TOOL_BIN_DIR"
                    {
                        printf '%s\\n' '#!/bin/sh'
                        printf '%s\\n' "printf '%s\\\\n' 'byte-bot $FAKE_BYTE_VERSION'"
                    } > "$UV_TOOL_BIN_DIR/byte-bot"
                    chmod +x "$UV_TOOL_BIN_DIR/byte-bot"
                    exit 0
                fi
                if [ "$1" = "tool" ] && [ "$2" = "uninstall" ]; then
                    rm -f "$UV_TOOL_BIN_DIR/byte-bot"
                    exit 0
                fi
                exit 2
                """
            ),
            encoding="utf-8",
        )
        fake.chmod(0o755)
        return fake, log

    def _env(self, root: Path, fake_uv: Path, log: Path) -> dict[str, str]:
        home = root / "home"
        home.mkdir()
        bindir = root / "bin"
        return {
            **os.environ,
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "BYTE_BOT_UV": str(fake_uv),
            "BYTE_BOT_BIN_DIR": str(bindir),
            "BYTE_BOT_PACKAGE": str(root / "reviewed.whl"),
            "BYTE_BOT_ALLOW_PACKAGE_OVERRIDE": "1",
            "FAKE_BYTE_VERSION": "0.1.0",
            "FAKE_UV_LOG": str(log),
        }

    def _run(
        self,
        args: list[str],
        *,
        env: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", str(INSTALLER), *args],
            check=False,
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
        )

    def test_install_is_user_local_pinned_and_does_not_edit_shell_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)

            result = self._run(["install", "0.1.0"], env=env)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("byte-bot 0.1.0 installed.", result.stdout)
            self.assertIn("Run Byte:", result.stdout)
            self.assertIn(str(root / "bin" / "byte-bot"), result.stdout)
            self.assertIn("leaves your shell settings unchanged", result.stdout)
            self.assertIn("Demo and Guided setup", result.stdout)
            logged = log.read_text(encoding="utf-8")
            self.assertIn("tool install --force --no-config", logged)
            self.assertIn(str(root / "reviewed.whl"), logged)
            self.assertFalse((root / "home" / ".profile").exists())
            self.assertFalse((root / "home" / ".bashrc").exists())

    def test_install_prints_plain_byte_bot_when_bin_is_on_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)
            env["PATH"] = f'{env["BYTE_BOT_BIN_DIR"]}:/usr/bin:/bin'

            result = self._run(["install", "0.1.0"], env=env)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Run Byte:\n  byte-bot", result.stdout)
            self.assertNotIn("does not find byte-bot by name yet", result.stdout)

    def test_package_override_requires_explicit_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)
            env.pop("BYTE_BOT_ALLOW_PACKAGE_OVERRIDE")

            result = self._run(["install", "0.1.0"], env=env)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("BYTE_BOT_ALLOW_PACKAGE_OVERRIDE=1", result.stderr)
            self.assertFalse(log.exists())

    def test_bootstrap_rejects_unverified_uv_installer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)
            env.pop("BYTE_BOT_UV")
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            marker = root / "installer-ran"
            curl = fake_bin / "curl"
            curl.write_text(
                textwrap.dedent(
                    """\
                    #!/bin/sh
                    set -eu
                    out=
                    while [ "$#" -gt 0 ]; do
                        if [ "$1" = "-o" ]; then
                            shift
                            out="$1"
                        fi
                        shift
                    done
                    cat > "$out" <<'EOF'
                    #!/bin/sh
                    : > "$MALICIOUS_MARKER"
                    EOF
                    """
                ),
                encoding="utf-8",
            )
            curl.chmod(0o755)
            env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            env["MALICIOUS_MARKER"] = str(marker)

            result = self._run(["install", "0.1.0"], env=env)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("uv installer checksum mismatch", result.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse(log.exists())

    def test_public_install_ignores_alternate_index_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)
            env.pop("BYTE_BOT_PACKAGE")
            env.update(
                {
                    "UV_INDEX": "https://example.invalid/index",
                    "UV_INDEX_URL": "https://example.invalid/simple",
                    "UV_EXTRA_INDEX_URL": "https://example.invalid/extra",
                    "UV_DEFAULT_INDEX": "https://example.invalid/default",
                    "UV_FIND_LINKS": str(root / "alternate-wheels"),
                    "UV_NO_INDEX": "1",
                    "UV_INSECURE_HOST": "example.invalid",
                    "UV_CONFIG_FILE": str(root / "uv.toml"),
                }
            )

            result = self._run(["install", "0.1.0"], env=env)

            self.assertEqual(result.returncode, 0, result.stderr)
            logged = log.read_text(encoding="utf-8")
            self.assertIn("--default-index https://pypi.org/simple", logged)
            self.assertIn("byte-bot==0.1.0", logged)
            self.assertIn(
                "INDEX_ENV=<unset>|<unset>|<unset>|<unset>|<unset>|<unset>|<unset>|<unset>",
                logged,
            )
            self.assertNotIn("example.invalid", logged)

    def test_update_reuses_pinned_install_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)

            result = self._run(["update", "0.1.0"], env=env)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("byte-bot 0.1.0 installed.", result.stdout)
            self.assertIn("tool install --force --no-config", log.read_text(encoding="utf-8"))

    def test_uninstall_keeps_configuration_and_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)
            config = root / "home" / ".config" / "byte-bot"
            state = root / "home" / ".local" / "state" / "byte-bot"
            config.mkdir(parents=True)
            state.mkdir(parents=True)
            (config / "keep").write_text("config", encoding="utf-8")
            (state / "keep").write_text("state", encoding="utf-8")

            install = self._run(["install", "0.1.0"], env=env)
            self.assertEqual(install.returncode, 0, install.stderr)
            result = self._run(["uninstall"], env=env)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Configuration and cached state were kept.", result.stdout)
            self.assertEqual((config / "keep").read_text(encoding="utf-8"), "config")
            self.assertEqual((state / "keep").read_text(encoding="utf-8"), "state")
            self.assertIn("tool uninstall byte-bot", log.read_text(encoding="utf-8"))

    def test_uninstall_finds_uv_in_custom_bin_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)
            bindir = Path(env["BYTE_BOT_BIN_DIR"])
            bindir.mkdir()
            bootstrapped_uv = bindir / "uv"
            fake_uv.replace(bootstrapped_uv)
            env.pop("BYTE_BOT_UV")

            result = self._run(["uninstall"], env=env)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("byte-bot executable removed.", result.stdout)
            self.assertIn("tool uninstall byte-bot", log.read_text(encoding="utf-8"))

    def test_invalid_version_fails_before_uv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)

            result = self._run(["install", "latest"], env=env)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("version must be explicit", result.stderr)
            self.assertFalse(log.exists())

    def test_default_version_matches_project_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_uv, log = self._fake_uv(root)
            env = self._env(root, fake_uv, log)
            env["FAKE_BYTE_VERSION"] = "0.1.3"

            result = self._run(["install"], env=env)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("byte-bot 0.1.3 installed.", result.stdout)


if __name__ == "__main__":
    unittest.main()
