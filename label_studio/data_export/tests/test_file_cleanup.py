import os
import tempfile
import threading
import zipfile
from importlib import import_module
from pathlib import Path
from typing import Any, Callable, NoReturn

import pytest
from data_export.api import async_convert
from data_export.models import ConvertedFormat, Converter, DataExport, Export
from django.conf import settings as django_settings
from django.core.files.base import ContentFile, File
from django.db import connection, connections
from django.db.models.deletion import Collector
from django.db.models.fields.files import FieldFile
from projects.api import ProjectAPI
from projects.models import Project
from projects.tests.factories import ProjectFactory
from pytest_django import DjangoCaptureOnCommitCallbacks
from pytest_django.fixtures import SettingsWrapper
from tasks.tests.factories import TaskFactory

# Some models are registered only once the URLs are loaded, as on the app's first request. A transaction test needs all
# of them, or Django cannot empty the database after it when this file runs on its own.
import_module(django_settings.ROOT_URLCONF)

pytestmark = pytest.mark.django_db


@pytest.fixture
def media_root(settings: SettingsWrapper, tmp_path: Path) -> Path:
    settings.MEDIA_ROOT = str(tmp_path / 'media')
    return tmp_path


@pytest.fixture
def export(media_root: Path) -> Export:
    project = ProjectFactory()
    export = Export.objects.create(project=project, created_by=project.created_by)
    export.file.save('fictional.json', ContentFile(b'[]'), save=True)
    return export


def test_deleting_an_export_deletes_its_file(
    export: Export, django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks
) -> None:
    """A stored export removed on its own takes its file with it."""
    path = export.file.path

    with django_capture_on_commit_callbacks(execute=True):
        export.delete()

    assert not os.path.exists(path)


def test_deleting_the_project_deletes_export_and_converted_files(
    export: Export, django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks
) -> None:
    """Deleting a project removes the files of its exports and their converted formats."""
    converted = ConvertedFormat.objects.create(project=export.project, export=export, export_type='CSV')
    converted.file.save('fictional.csv', ContentFile(b'id'), save=True)
    paths = [export.file.path, converted.file.path]

    with django_capture_on_commit_callbacks(execute=True):
        export.project.delete()

    assert not any(os.path.exists(path) for path in paths)


def test_download_export_leaves_no_copy_on_disk(settings: SettingsWrapper, tmp_path: Path) -> None:
    """Building a download export keeps no working copy of the data in the export directory."""
    settings.EXPORT_DIR = str(tmp_path)
    project = ProjectFactory()
    TaskFactory(project=project)

    out, _, filename = DataExport.generate_export_file(project, [{'id': 1, 'data': {}}], 'JSON', False, {})
    out.close()

    assert filename.endswith('.json')
    assert os.listdir(tmp_path) == []


def _fail_conversion(converter: Converter, input_data: str, output_dir: str, *args: Any, **kwargs: Any) -> NoReturn:
    raise RuntimeError('conversion failed')


def _convert_to_two_files(converter: Converter, input_data: str, output_dir: str, *args: Any, **kwargs: Any) -> None:
    for name in ('fictional-1.txt', 'fictional-2.txt'):
        with open(os.path.join(output_dir, name), 'w') as f:
            f.write('fictional')


@pytest.mark.parametrize('convert', [_fail_conversion, _convert_to_two_files], ids=['failed', 'multi-file'])
def test_download_export_leaves_no_working_files(
    convert: Callable[..., None], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Neither a failed conversion nor a zipped multi-file export leaves the data in the temporary folder."""
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(Converter, 'convert', convert)
    project = ProjectFactory()

    try:
        out, _, filename = DataExport.generate_export_file(project, [{'id': 1, 'data': {}}], 'CSV', False, {})
    except RuntimeError:
        assert convert is _fail_conversion
    else:
        with out, zipfile.ZipFile(out) as archive:
            assert filename.endswith('.zip')
            assert sorted(archive.namelist()) == ['fictional-1.txt', 'fictional-2.txt']

    assert os.listdir(tmp_path) == []


def _in_another_connection(work: Callable[[], None], errors: list[BaseException]) -> None:
    def run() -> None:
        try:
            work()
        except BaseException as error:  # noqa: BLE001
            errors.append(error)
        finally:
            connections.close_all()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('order', ['published during the deletion', 'deleted during the publication'])
@pytest.mark.parametrize('model', [Export, ConvertedFormat], ids=['export', 'conversion'])
def test_publication_racing_a_deletion_keeps_file_and_row_together(
    model: type[Export | ConvertedFormat], order: str, media_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An export or conversion that finishes while its project is deleted leaves no file without a row: published
    after Django has looked up the rows to delete, the file goes with its row; recorded after the deletion has
    committed, it is not kept."""
    if connection.vendor != 'postgresql':
        pytest.skip('needs a second connection committing while the other operation runs')
    project = ProjectFactory()
    snapshot = Export.objects.create(project=project, created_by=project.created_by, status=Export.Status.COMPLETED)
    if model is ConvertedFormat:
        snapshot.file.save('fictional.json', ContentFile(b'[]'), save=True)
        row: Export | ConvertedFormat = ConvertedFormat.objects.create(
            project=project, export=snapshot, export_type='CSV'
        )

        def convert_file(self: Export, to_format: str, *args: Any, **kwargs: Any) -> File:
            return ContentFile(b'id\n1\n', name='fictional.csv')

        monkeypatch.setattr(Export, 'convert_file', convert_file)

        def publish() -> None:
            async_convert(row.pk, 'CSV', project, 'http://localhost')

    else:
        row = snapshot

        def publish() -> None:
            snapshot.export_to_file()

    def delete() -> None:
        ProjectAPI().perform_destroy(Project.objects.get(pk=project.pk))

    errors: list[BaseException] = []
    started = False
    if order == 'published during the deletion':
        # publish once the deletion has looked up the rows to delete, before it deletes them
        lookup = Collector.collect

        def collect(self: Collector, *args: Any, **kwargs: Any) -> None:
            nonlocal started
            outermost = not started
            started = True
            lookup(self, *args, **kwargs)
            if outermost:
                _in_another_connection(publish, errors)

        monkeypatch.setattr(Collector, 'collect', collect)
        delete()
    else:
        # delete and commit just before the publication stores its file
        store = FieldFile.save

        def save(self: FieldFile, *args: Any, **kwargs: Any) -> None:
            nonlocal started
            if not started:
                started = True
                _in_another_connection(delete, errors)
            store(self, *args, **kwargs)

        monkeypatch.setattr(FieldFile, 'save', save)
        try:
            publish()
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    assert started
    assert errors == []
    assert not model.objects.filter(pk=row.pk).exists()
    assert [path.name for path in (media_root / 'media').rglob('*') if path.is_file()] == []
