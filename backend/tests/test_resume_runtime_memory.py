import builtins
import io
import os

from app.services import resume_generation


def test_runtime_cache_advice_is_limited_to_executable_mappings(tmp_path, monkeypatch):
    mapping_lines = []
    runtime_paths = {}
    for index in range(resume_generation._MAX_ADVISED_RUNTIME_FILES + 20):
        path = tmp_path / f"runtime-{index:03}.so"
        path.write_bytes(b"x" * (512 * 1024))
        mapped_path = f"/runtime/runtime-{index:03}.so"
        runtime_paths[mapped_path] = os.fspath(path)
        mapping_lines.append(f"1000-2000 r-xp 00000000 00:00 1 {mapped_path}\n")
    data_path = tmp_path / "mapped-data.bin"
    data_path.write_bytes(b"x" * 1024)
    runtime_paths["/runtime/mapped-data.bin"] = os.fspath(data_path)
    mapping_lines.append("2000-3000 rw-p 00000000 00:00 2 /runtime/mapped-data.bin\n")

    real_open = builtins.open

    def open_maps(path, *args, **kwargs):
        if path == f"/proc/{os.getpid()}/maps":
            return io.StringIO("".join(mapping_lines))
        return real_open(path, *args, **kwargs)

    advised = []
    opened_paths = []
    real_os_open = os.open
    real_os_stat = os.stat

    def open_runtime_path(path, flags, *args, **kwargs):
        opened_paths.append(path)
        return real_os_open(runtime_paths.get(path, path), flags, *args, **kwargs)

    def stat_runtime_path(path, *args, **kwargs):
        return real_os_stat(runtime_paths.get(path, path), *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_maps)
    monkeypatch.setattr(os, "open", open_runtime_path)
    monkeypatch.setattr(os, "stat", stat_runtime_path)
    monkeypatch.setattr(os, "posix_fadvise", lambda fd, offset, length, advice: advised.append(length), raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)

    result = resume_generation._trim_unused_runtime_memory()

    assert result["code_cache_files_advised"] <= resume_generation._MAX_ADVISED_RUNTIME_FILES
    assert result["code_cache_bytes_advised"] <= resume_generation._MAX_ADVISED_RUNTIME_BYTES
    assert sum(advised) == result["code_cache_bytes_advised"]
    assert result["code_cache_bytes_advised"] == resume_generation._MAX_ADVISED_RUNTIME_BYTES
    assert len(advised) <= resume_generation._MAX_ADVISED_RUNTIME_FILES
    assert "/runtime/mapped-data.bin" not in opened_paths
