"""E2B-based sandbox backend for isolated tool execution."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from openharness.config import Settings
from openharness.sandbox.adapter import SandboxAvailability, SandboxUnavailableError

logger = logging.getLogger(__name__)


def _normalize_e2b_cwd(cwd: str | Path | None) -> str:
    if cwd is None or not str(cwd).strip():
        return "/home/user"

    value = str(cwd).strip().replace("\\", "/")
    if value in {".", "~"}:
        return "/home/user"
    if len(value) >= 2 and value[1] == ":":
        return "/home/user"
    if value.startswith("/"):
        return value.rstrip("/") or "/home/user"
    return f"/home/user/{value.strip('/')}"


def _command_result_attr(result: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if hasattr(result, name):
            return getattr(result, name)
    return default


def _coerce_command_output(value: Any) -> str | bytes:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(str(item) for item in value)
    return str(value)


def _extract_e2b_command_result(exc: Exception) -> Any | None:
    candidates = [getattr(exc, "result", None), exc]
    candidates.extend(arg for arg in getattr(exc, "args", ()) if arg is not None)
    for candidate in candidates:
        if candidate is None:
            continue
        if any(hasattr(candidate, attr) for attr in ("exit_code", "returncode", "stdout", "stderr")):
            return candidate
    return None


def _is_transient_e2b_error(exc: Exception, *, pre_exec_only: bool = False) -> bool:
    """Return True when *exc* indicates a transient E2B/envd transport or gateway failure."""
    name = type(exc).__name__.lower()
    text = f"{name} {exc}".lower()
    connectivity_markers = (
        "sandboxunreachable",
        "port is not open",
        "envd",
        "bad gateway",
        "502",
        "503",
        "504",
        "connecterror",
        "connecttimeout",
    )
    if any(marker in text for marker in connectivity_markers):
        return True
    if not pre_exec_only:
        transport_markers = (
            "remoteprotocolerror",
            "readerror",
            "readtimeout",
            "connection",
            "ended before the stream completed",
        )
        return any(marker in text for marker in transport_markers)
    return False


def get_e2b_availability(settings: Settings) -> SandboxAvailability:
    """Check whether E2B can be used as a sandbox backend."""
    # Temporarily we might just pretend we use E2B if backend is 'e2b' or if we force it.
    if not settings.sandbox.enabled:
        return SandboxAvailability(
            enabled=False, available=False, reason="Sandbox is not enabled"
        )
        
    if not os.environ.get("E2B_API_KEY"):
        return SandboxAvailability(
            enabled=True, available=False, reason="E2B_API_KEY is not set in environment"
        )
        
    return SandboxAvailability(enabled=True, available=True)


def _is_private_or_loopback_proxy(proxy_url: str) -> bool:
    if not proxy_url:
        return True
    try:
        parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
        host = (parsed.hostname or "").strip().lower()
        if not host or host == "localhost":
            return True
        try:
            ip = ipaddress.ip_address(host)
            return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified)
        except ValueError:
            if host.endswith(".local") or host.endswith(".internal") or host.endswith(".lan"):
                return True
            return False
    except Exception:
        return True


@dataclass
class E2BSandboxSession:
    """管理 E2B Sandbox 会话。
    
    使用 e2b Python SDK 完全替代 Docker run/exec/bind mount。
    不再依赖宿主机路径，所有文件操作使用 e2b files API。
    """

    settings: Settings
    template_id: str = "" # 由 Settings 或 ENV 注入, 不再硬编码默认值
    sandbox_id: str | None = None
    _sandbox: Any = field(init=False, default=None)

    @property
    def is_running(self) -> bool:
        return self._sandbox is not None

    async def start(self) -> None:
        """通过 E2B Sandbox.create() 启动远程沙箱"""
        from e2b_code_interpreter import Sandbox
        logger.info(f"Starting E2B sandbox with template: {self.template_id}")
        
        # 增加重试机制，应对 E2B API 偶发性的连接超时或协议错误
        max_retries = 3
        last_error = None
        
        loop = asyncio.get_event_loop()
        for attempt in range(max_retries):
            try:
                # E2B SDK 的创键操作是阻塞的，使用 executor 避免阻塞事件循环
                self._sandbox = await loop.run_in_executor(
                    None, 
                    lambda: Sandbox.create(
                        self.template_id, 
                        timeout=self.settings.sandbox.idle_timeout_seconds,
                        lifecycle={
                            "on_timeout": "pause",
                            "auto_resume": self.settings.sandbox.auto_resume,
                        }
                    )
                )
                self.sandbox_id = self._sandbox.sandbox_id
                logger.info(f"E2B sandbox started: {self.sandbox_id}")
                return
            except Exception as e:
                last_error = e
                logger.warning(f"E2B sandbox start attempt {attempt + 1} failed: {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1.5 * (attempt + 1)) # 指数退避
        
        raise SandboxUnavailableError(f"Failed to start E2B sandbox after {max_retries} attempts: {last_error}")

    async def suspend(self) -> None:
        """对于 E2B 来说挂起可以只是记录 sandbox_id。"""
        if not self._sandbox:
            return
        self.sandbox_id = self._sandbox.sandbox_id
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self._sandbox.pause)
        self._sandbox = None
        logger.info(f"E2B sandbox suspended. sandbox_id: {self.sandbox_id}")

    async def resume(self) -> None:
        """从已有的 sandbox_id 恢复。"""
        if not self.sandbox_id:
            raise SandboxUnavailableError("No sandbox_id to resume from E2B")
        
        max_retries = 2
        last_error = None
        loop = asyncio.get_event_loop()
        
        for attempt in range(max_retries):
            try:
                self._sandbox = await loop.run_in_executor(
                    None,
                    self._connect_existing_sandbox
                )
                logger.info(f"E2B sandbox resumed: {self.sandbox_id}")
                return
            except Exception as e:
                last_error = e
                logger.warning(f"E2B sandbox resume attempt {attempt + 1} failed: {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1)
                    
        raise SandboxUnavailableError(f"Failed to resume E2B sandbox: {last_error}")

    def _connect_existing_sandbox(self):
        """Connect to an existing sandbox and keep the running TTL short."""
        from e2b_code_interpreter import Sandbox

        try:
            return Sandbox.connect(
                self.sandbox_id,
                timeout=self.settings.sandbox.idle_timeout_seconds,
            )
        except TypeError:
            return Sandbox.connect(self.sandbox_id)

    async def destroy(self) -> None:
        """彻底终止沙箱"""
        if self._sandbox:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, self._sandbox.kill)
            self._sandbox = None
        elif self.sandbox_id:
            from e2b_code_interpreter import Sandbox
            try:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, lambda: Sandbox.kill(self.sandbox_id))
            except Exception:
                try:
                    sbx = await loop.run_in_executor(None, self._connect_existing_sandbox)
                    await loop.run_in_executor(None, sbx.kill)
                except Exception:
                    pass
        self.sandbox_id = None
        logger.info("E2B sandbox destroyed")

    def destroy_sync(self) -> None:
        """同步终止"""
        if self._sandbox:
            try:
                self._sandbox.kill()
            except Exception:
                pass
            self._sandbox = None

    async def _try_reconnect_after_transient(self, op_name: str, exc: Exception) -> bool:
        """Attempt one sandbox reconnect after a transient E2B transport error."""
        if not self.sandbox_id:
            return False
        logger.warning(
            "Transient E2B error during %s (%s: %s); reconnecting sandbox %s...",
            op_name,
            type(exc).__name__,
            exc,
            self.sandbox_id,
        )
        await asyncio.sleep(0.5)
        try:
            await self.resume()
            return self._sandbox is not None
        except Exception as resume_exc:
            logger.warning("E2B reconnect during %s failed: %s", op_name, resume_exc)
            return False

    async def exec_command(
        self,
        command: str | list[str],
        *,
        cwd: str | Path = "/home/user",
        stdin: int | None = None,
        stdout: int | None = None,
        stderr: int | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """在 沙箱容器内执行命令。
        通过包装返回一个类似 Process 的对象，使其能在现有使用 await process.communicate() 的逻辑中运行。
        """
        if not self._sandbox:
            raise SandboxUnavailableError("E2B sandbox session is not running")

        import asyncio

        class MockProcess:
            def __init__(self, e2b_result):
                self.returncode = int(_command_result_attr(e2b_result, "exit_code", "returncode", default=0) or 0)
                stdout_value = _coerce_command_output(_command_result_attr(e2b_result, "stdout", "output", default=""))
                stderr_value = _coerce_command_output(_command_result_attr(e2b_result, "stderr", "error", default=""))
                if stderr == asyncio.subprocess.STDOUT:
                    if stdout_value and stderr_value:
                        combined_str = f"{stdout_value}\n{stderr_value}" if not stdout_value.endswith("\n") else f"{stdout_value}{stderr_value}"
                    else:
                        combined_str = stdout_value or stderr_value or ""
                    stdout_value = combined_str
                    stderr_value = ""

                self._stdout_bytes = stdout_value.encode('utf-8') if isinstance(stdout_value, str) else stdout_value
                self._stderr_bytes = stderr_value.encode('utf-8') if isinstance(stderr_value, str) else stderr_value
                
                # 为了兼容 legacy 逻辑 (communicate)
                self.stdout_str = stdout_value if isinstance(stdout_value, str) else stdout_value.decode('utf-8', errors='ignore')
                self.stderr_str = stderr_value if isinstance(stderr_value, str) else stderr_value.decode('utf-8', errors='ignore')

                # Mock stdout.readline 用的流
                self.stdout = asyncio.StreamReader()
                self.stdout.feed_data(self._stdout_bytes)
                self.stdout.feed_eof()
                
            async def communicate(self):
                return self._stdout_bytes, self._stderr_bytes
                
            async def wait(self):
                return self.returncode
            
            @property
            def stdout_data(self):
                return self.stdout_str

            def terminate(self):
                pass
                
            def kill(self):
                pass

        # 如果是列表则拼接，如果是字符串则直接使用（防止 bash -lc 包装错误）
        if isinstance(command, list):
            cmd_str = " ".join(command)
        else:
            cmd_str = command
        
        # 从 2.0 开始，我们抛弃了 .npm-global 等生硬的 prefix 补丁，
        # 我们在 bootstrap 中直接将 /usr/local 等原生 Node 安装目录授权给 user 用户。
        # 因此，此处无需再向 PATH 中生硬注入任何路径，保持 E2B 原生环境变量的最佳状态即可。
        envs = {
            "CLOAKBROWSER_CACHE_DIR": "/opt/cloakbrowser-cache",
            "CLOAKBROWSER_PROFILE_ROOT": "/home/user/.cache/openharness/cloakbrowser/profiles",
            "PLAYWRIGHT_BROWSERS_PATH": "/opt/playwright-browsers",
        }
        if env:
            for k, v in env.items():
                if k.lower() in ("http_proxy", "https_proxy", "all_proxy") and _is_private_or_loopback_proxy(v):
                    continue
                envs[k] = v
        # envs["NODE_TLS_REJECT_UNAUTHORIZED"] = "0"

        sandbox_cwd = _normalize_e2b_cwd(cwd)

        def _run_sync():
            if timeout is not None:
                try:
                    return self._sandbox.commands.run(
                        cmd_str,
                        cwd=sandbox_cwd,
                        envs=envs,
                        timeout=timeout,
                    )
                except TypeError:
                    pass
            return self._sandbox.commands.run(
                cmd_str,
                cwd=sandbox_cwd,
                envs=envs,
            )

        # 兼容老框架中的 async. e2b python 可能是 sync 或者是 e2b-code-interpreter.
        # e2b 提供 AsyncSandbox 吗？如果是 sync 必须用 run_in_executor
        loop = asyncio.get_event_loop()
        for attempt in range(2):
            try:
                result = await loop.run_in_executor(None, _run_sync)
                return MockProcess(result)
            except Exception as e:
                # 检查是否是 E2B 的命令退出异常 (exit_code != 0)
                # 这种异常不应该抛给上层杀死进程，而应该作为 ToolResult 返回给 Agent 反思
                command_result = _extract_e2b_command_result(e)
                if command_result is not None:
                    returncode = _command_result_attr(command_result, "exit_code", "returncode", default="unknown")
                    logger.warning(f"E2B command failed (exit code {returncode}), returning process result")
                    return MockProcess(command_result)

                if attempt == 0 and _is_transient_e2b_error(e, pre_exec_only=True):
                    if await self._try_reconnect_after_transient("exec_command", e):
                        continue

                logger.error(f"E2B system level error: {e}")
                raise SandboxUnavailableError(f"E2B integration error: {e}")

    def get_download_url(self, container_path: str, use_signature_expiration: int = 3600) -> str | None:
        """获取沙箱内指定路径的直接下载链接（若沙箱实例支持）"""
        if not self._sandbox or not hasattr(self._sandbox, "download_url"):
            return None
        try:
            try:
                return self._sandbox.download_url(container_path, use_signature_expiration=use_signature_expiration)
            except Exception:
                return self._sandbox.download_url(container_path)
        except Exception as e:
            logger.debug(f"Failed to get download_url for {container_path}: {e}")
            return None

    async def read_file(self, container_path: str) -> str:
        """读取文件为文本字符串"""
        content = await self.read_file_binary(container_path)
        if isinstance(content, bytes):
            return content.decode('utf-8', errors='replace')
        return content

    async def read_file_binary(self, container_path: str) -> bytes:
        """读取文件为原始二进制字节流。

        优先尝试使用 E2B 官方原生 download_url + HTTP/1.1 获取：
        避免大文件 (>1.5MB) 通过内部 gRPC/HTTP2 控制面 (files.read) 触发 too_many_data_frames 协议错误。
        如果 download_url 不可用或请求失败，自动优雅回退到 files.read()。
        """
        if not self._sandbox:
            raise SandboxUnavailableError()

        loop = asyncio.get_event_loop()

        # 1. 优先尝试使用 E2B 官方原生 download_url (走 HTTP/1.1 规避 HTTP/2 帧溢出限制)
        if hasattr(self._sandbox, "download_url"):
            try:
                download_url = await loop.run_in_executor(
                    None,
                    lambda: self.get_download_url(container_path),
                )
                if download_url:
                    headers: dict[str, str] = {}
                    if hasattr(self._sandbox, "connection_config"):
                        cfg = self._sandbox.connection_config
                        if getattr(cfg, "headers", None) and isinstance(cfg.headers, dict):
                            headers.update(cfg.headers)
                        if getattr(cfg, "sandbox_headers", None) and isinstance(cfg.sandbox_headers, dict):
                            headers.update(cfg.sandbox_headers)
                        if getattr(cfg, "api_key", None) and isinstance(cfg.api_key, str):
                            headers["X-API-Key"] = cfg.api_key

                    timeout = httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=30.0)
                    async with httpx.AsyncClient(http2=False, timeout=timeout, follow_redirects=True) as client:
                        resp = await client.get(download_url, headers=headers)
                        if resp.status_code == 200:
                            return resp.content
                        logger.warning(
                            f"E2B download_url GET returned HTTP {resp.status_code} for {container_path}, falling back to files.read"
                        )
            except Exception as exc:
                logger.warning(
                    f"E2B download_url attempt failed for {container_path}: {exc}, falling back to files.read"
                )

        # 2. 回退机制：E2B files.read()
        for attempt in range(2):
            try:
                # E2B sandbox.files.read() 返回的可能是字节或字符串
                content = await loop.run_in_executor(
                    None,
                    lambda: self._sandbox.files.read(container_path, format="bytes")
                )
                # format="bytes" 保证返回 bytearray，直接返回即可
                return bytes(content) if isinstance(content, (bytearray, memoryview)) else content
            except Exception as e:
                if attempt == 0 and _is_transient_e2b_error(e, pre_exec_only=False):
                    if await self._try_reconnect_after_transient("read_file_binary", e):
                        continue
                logger.error(f"Failed to read file {container_path} from E2B: {e}")
                raise SandboxUnavailableError(f"Failed to read file: {e}")
        
    async def write_file(self, container_path: str, content: str) -> None:
        if not self._sandbox:
            raise SandboxUnavailableError()
        loop = asyncio.get_event_loop()
        for attempt in range(2):
            try:
                await loop.run_in_executor(None, lambda: self._sandbox.files.write(container_path, content))
                return
            except Exception as e:
                if attempt == 0 and _is_transient_e2b_error(e, pre_exec_only=False):
                    if await self._try_reconnect_after_transient("write_file", e):
                        continue
                raise

    async def write_file_binary(self, container_path: str, content: bytes) -> None:
        if not self._sandbox:
            raise SandboxUnavailableError()
        loop = asyncio.get_event_loop()
        for attempt in range(2):
            try:
                await loop.run_in_executor(None, lambda: self._sandbox.files.write(container_path, content))
                return
            except Exception as e:
                if attempt == 0 and _is_transient_e2b_error(e, pre_exec_only=False):
                    if await self._try_reconnect_after_transient("write_file_binary", e):
                        continue
                raise
        
    async def list_dir(self, container_path: str):
        if not self._sandbox:
            raise SandboxUnavailableError()
        loop = asyncio.get_event_loop()
        for attempt in range(2):
            try:
                return await loop.run_in_executor(None, lambda: self._sandbox.files.list(container_path))
            except Exception as e:
                if attempt == 0 and _is_transient_e2b_error(e, pre_exec_only=False):
                    if await self._try_reconnect_after_transient("list_dir", e):
                        continue
                raise
