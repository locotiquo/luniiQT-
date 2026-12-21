import json
import os
import re
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from uuid import UUID

import py7zr


_UUID_FIELD = re.compile(r'"uuid"\s*:\s*"([^"]+)"')


def _new_uuid(old_value, reserved):
    try:
        base = re.sub(r"[^0-9a-fA-F]", "", old_value).lower().ljust(8, "0")[:8]
        candidate = f"{base}-{str(uuid.uuid4())[9:]}"
    except Exception:
        candidate = str(uuid.uuid4())
    while candidate in reserved:
        candidate = str(uuid.uuid4())
    reserved.add(candidate)
    return candidate


def _read_archive_names(path):
    if path.lower().endswith(".zip"):
        with zipfile.ZipFile(path, "r") as archive:
            return archive.namelist()
    with py7zr.SevenZipFile(path, mode="r") as archive:
        return archive.getnames()


def _archive_path_uuid(names):
    for name in names:
        parts = PurePosixPath(name).parts
        for part in parts[:-1] if len(parts) > 1 else parts:
            if len(part) >= 16:
                return part
    return None


def _archive_primary_uuid(names, story_json):
    if isinstance(story_json, dict):
        # STUdio identifies the story by its first stage node UUID.
        nodes = story_json.get("stageNodes")
        if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict):
            value = nodes[0].get("uuid")
            if isinstance(value, str) and value:
                return value
    path_uuid = _archive_path_uuid(names)
    if path_uuid:
        return path_uuid
    if isinstance(story_json, dict):
        value = story_json.get("uuid")
        if isinstance(value, str) and value:
            return value
    return None


def prepare_uuid_archive(archive_path, loaded_stories, confirm_duplicate, use_uuid4=False):
    """Repair invalid UUIDs and resolve duplicates in ZIP/7Z archives only.

    Returns (path_to_import, temporary_path). The temporary file is None when
    the original archive can be imported unchanged, or when the user cancels.
    """
    extension = os.path.splitext(archive_path)[1].lower()
    if extension not in (".zip", ".7z"):
        return archive_path, None

    names = _read_archive_names(archive_path)
    story_json_name = next((name for name in names if name == "story.json"), None)
    story_json_text = None
    story_json = None
    if story_json_name:
        try:
            if extension == ".zip":
                with zipfile.ZipFile(archive_path, "r") as archive:
                    story_json_text = archive.read(story_json_name).decode("utf-8")
            else:
                with py7zr.SevenZipFile(archive_path, mode="r") as archive:
                    content = archive.read([story_json_name])
                    story_json_text = content[story_json_name].read().decode("utf-8")
            story_json = json.loads(story_json_text)
        except (UnicodeDecodeError, ValueError, KeyError):
            story_json_text = None
            story_json = None

    primary = _archive_primary_uuid(names, story_json)
    replacements = {}
    reserved = {str(story.uuid) for story in loaded_stories}

    def make_uuid(old_value):
        if use_uuid4:
            candidate = str(uuid.uuid4())
            while candidate in reserved:
                candidate = str(uuid.uuid4())
            reserved.add(candidate)
            return candidate
        return _new_uuid(old_value, reserved)

    if story_json_text is not None:
        for old_uuid in set(_UUID_FIELD.findall(story_json_text)):
            try:
                UUID(old_uuid)
            except (ValueError, AttributeError):
                replacements[old_uuid] = make_uuid(old_uuid)

    path_uuid = _archive_path_uuid(names)
    if path_uuid:
        try:
            UUID(path_uuid)
        except ValueError:
            replacements.setdefault(path_uuid, make_uuid(path_uuid))

    if primary:
        try:
            parsed_primary = UUID(primary)
            canonical_primary = str(parsed_primary)
            if canonical_primary in loaded_stories:
                existing = loaded_stories.get_story(parsed_primary)
                story_name = getattr(existing, "name", None) or canonical_primary
                if not confirm_duplicate or not confirm_duplicate(story_name):
                    return None, None
                replacements[primary] = make_uuid(primary)
                # Also catch alternate casing/formatting of this UUID.
                replacements[str(parsed_primary)] = replacements[primary]
        except ValueError:
            replacements.setdefault(primary, make_uuid(primary))

    if not replacements:
        return archive_path, None

    def replace_text(value):
        for old, new in replacements.items():
            value = value.replace(old, new)
        return value

    def replace_json(value):
        for old, new in replacements.items():
            value = value.replace(f'"{old}"', f'"{new}"')
        return value

    if extension == ".zip":
        fd, output_path = tempfile.mkstemp(suffix=".zip", prefix="luniiqt_uuid_")
        os.close(fd)
        try:
            with zipfile.ZipFile(archive_path, "r") as source, zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as target:
                for item in source.infolist():
                    new_name = replace_text(item.filename)
                    data = source.read(item.filename)
                    if item.filename == "story.json" and story_json_text is not None:
                        data = replace_json(story_json_text).encode("utf-8")
                    target.writestr(new_name, data)
        except Exception:
            os.unlink(output_path)
            raise
        return output_path, output_path

    work_dir = tempfile.mkdtemp(prefix="luniiqt_uuid_")
    output_path = work_dir + ".7z"
    try:
        with py7zr.SevenZipFile(archive_path, mode="r") as source:
            source.extractall(path=work_dir)

        for root, dirs, files in os.walk(work_dir, topdown=False):
            for filename in files:
                old_path = os.path.join(root, filename)
                new_path = os.path.join(root, replace_text(filename))
                if new_path != old_path:
                    os.replace(old_path, new_path)
            for dirname in dirs:
                old_path = os.path.join(root, dirname)
                new_path = os.path.join(root, replace_text(dirname))
                if new_path != old_path:
                    os.replace(old_path, new_path)

        json_path = os.path.join(work_dir, "story.json")
        if story_json_text is not None and os.path.isfile(json_path):
            with open(json_path, "w", encoding="utf-8") as stream:
                stream.write(replace_json(story_json_text))

        with py7zr.SevenZipFile(output_path, mode="w") as target:
            for root, _, files in os.walk(work_dir):
                for filename in files:
                    full_path = os.path.join(root, filename)
                    arcname = os.path.relpath(full_path, work_dir).replace(os.sep, "/")
                    target.write(full_path, arcname=arcname)
    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        if os.path.exists(output_path):
            os.unlink(output_path)
        raise
    shutil.rmtree(work_dir, ignore_errors=True)
    return output_path, output_path
