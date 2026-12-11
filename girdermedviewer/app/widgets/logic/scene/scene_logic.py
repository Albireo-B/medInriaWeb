import logging
from pathlib import Path
from typing import Any

from dataclasses import dataclass

from trame_dataclass.v2 import StateDataModel, Sync, get_instance
from trame_server import Server
from undo_stack import Signal
from vtk import vtkImageData

from ...ui import SceneState, SceneUI
from ...utils import (
    FilterType,
    Preset,
    PresetParser,
    load_volume,
)
from ..base_logic import BaseLogic
from ..vtk.views_logic import ViewsLogic
from .filters import FILTER_MAP
from .filters.segmentation_filter_logic import (
    SegmentationFilterLogic,
    SegmentDisplay,
    SegmentProperties,
)
from .handlers.mesh_handler import MeshHandler
from .handlers.object_handler import ObjectHandler
from .handlers.segmentation_handler import SegmentationHandler
from .handlers.volume_handler import VolumeHandler
from .objects.mesh_object_logic import MeshObjectLogic
from .objects.scene_object_logic import SceneObject, SceneObjectGUI, SceneObjectLogic
from .objects.volume_object_logic import VolumeObjectLogic

logger = logging.getLogger(__name__)


class SceneGUI(StateDataModel):
    expanded_object = Sync(str, list)


class Scene(StateDataModel):
    volume_presets = Sync(list[Preset], list, has_dataclass=True)
    color_presets = Sync(list[Preset], list, has_dataclass=True)
    objects = Sync(list[SceneObject], list, has_dataclass=True)
    gui = Sync(SceneGUI, has_dataclass=True)


MANUAL_SEGMENTATION_SOURCE_KEY = "__manual__"


@dataclass
class PendingSegmentationRestore:
    object_id: str
    labelmap: Any
    file_name: str
    segmentation_meta: dict[str, Any]


class SceneLogic(BaseLogic[SceneState]):
    object_added = Signal(str)
    object_removed = Signal(str, str)
    object_load_canceled = Signal(str)
    # object_id, folder_id, filename, overwrite
    object_save_requested = Signal(str, str, str, bool)
    # source Girder item id to load automatically
    segmentation_source_load_requested = Signal(str)
    segment_selected = Signal(vtkImageData, int)
    segment_cleared = Signal(vtkImageData, int)

    def __init__(self, server: Server, views_logic: ViewsLogic) -> None:
        super().__init__(server, SceneState)

        self.scene = Scene(self.server, gui=SceneGUI(self.server))
        self.data.scene_id = self.scene._id
        self.object_logics: dict[str, SceneObjectLogic] = {}
        # pending segmentation restores keyed by source Girder item id
        self._pending_segmentations: dict[str, list[dict[str, Any]]] = {}
        # scene objects for segmentation items, kept out of the visible scene until restored
        self._pending_segmentation_objects: dict[str, SceneObject] = {}
        self._init_presets(views_logic)

        self.bind_changes({self.name.folder_dialog_visible: self._on_folder_dialog_visibility_changed})
        self.mesh_handler = MeshHandler(self.server, views_logic)
        self.volume_handler = VolumeHandler(self.server, views_logic)
        self.segmentation_handler = SegmentationHandler(self.server, views_logic)
        self.segmentation_handler.segment_selected.connect(self.segment_selected)
        self.segmentation_handler.segment_cleared.connect(self.segment_cleared)
        self.server.controller.on_client_connected.add(self._clear_scene_on_client_connected)

    def _get_presets_from_preset_parser(self, preset_parser: PresetParser) -> list[Preset]:
        return [
            Preset(self.server, title=name, props={"data": data})
            for name, data in preset_parser.get_presets_icons_url()
        ]

    def _get_object_handler(self, object_logic) -> ObjectHandler:
        if isinstance(object_logic, SegmentationFilterLogic):
            return self.segmentation_handler
        if isinstance(object_logic, VolumeObjectLogic):
            return self.volume_handler
        return self.mesh_handler

    def _init_presets(self, views_logic: ViewsLogic) -> None:
        self.scene.volume_presets = self._get_presets_from_preset_parser(views_logic.volume_preset_parser)
        self.scene.color_presets = self._get_presets_from_preset_parser(views_logic.color_preset_parser)

    def _create_file_object_logic(
        self, file_path: str, scene_object: SceneObject
    ) -> MeshObjectLogic | VolumeObjectLogic:
        """Determines type based on file extension and upgrades the object."""
        # Upgrade object dynamically
        if self.mesh_handler.supports_file(file_path):
            return self.mesh_handler.get_logic_type(file_path)(self.server, scene_object)
        if self.volume_handler.supports_file(file_path):
            return VolumeObjectLogic(self.server, scene_object)
        raise ValueError("Unsupported file extension")

    def _create_filter_object_logic(
        self, input_object_logic: SceneObjectLogic, filter_type: FilterType
    ) -> SceneObjectLogic:
        filter_object_logic_type = FILTER_MAP.get(filter_type)
        if filter_object_logic_type is None:
            raise ValueError(f"No logic associated to filter type: {filter_type.value}")

        base_name = input_object_logic.scene_object.name
        if "." in base_name:
            base_name = base_name.rsplit(".", 1)[0]

        filter_object = SceneObject(
            self.server,
            name=f"{base_name}_{filter_type.value}",
            filter_type=filter_type,
        )
        self.add_object(filter_object)

        filter_object_logic = filter_object_logic_type(
            original_logic=input_object_logic,
            server=self.server,
            scene_object=filter_object,
        )
        # Own identity stays None until saved; source image reference is used for segmentation metadata.
        filter_object_logic.source_database_id = input_object_logic.source_database_id
        filter_object_logic.source_image_database_id = input_object_logic.source_database_id
        filter_object_logic.source_file_name = input_object_logic.source_file_name
        return filter_object_logic

    def _cancel_load(self, object_id: str) -> None:
        scene_object = next((obj for obj in self.scene.objects if obj._id == object_id), None)
        if scene_object is not None:
            self.object_load_canceled(object_id)
        else:
            logger.debug(f"Scene object {object_id} does not exist.")

    def _remove_object_from_views(self, object_id: str, is_dependent: bool = False) -> None:
        object_logic = self.object_logics.get(object_id)
        if object_logic is None:
            return

        self.object_logics.pop(object_id)
        object_handler = self._get_object_handler(object_logic)
        if is_dependent:
            object_handler.unregister_object_from_views(object_logic)
        else:
            object_handler.remove_object_from_views(object_logic)

    def _remove_object(self, object_id: str) -> None:
        scene_object = get_instance(object_id)
        database_id = scene_object.database_id if isinstance(scene_object, SceneObject) else None
        self._pending_segmentation_objects.pop(object_id, None)
        self.scene.objects = [obj for obj in self.scene.objects if obj != scene_object]
        if not isinstance(scene_object, SceneObject):
            logger.debug(f"Id {object_id} does not match a SceneObject.")
            return
        if database_id is not None:
            self.object_removed(object_id, database_id)
            # If a source image failed to load, offer manual source selection for pending segmentations.
            if database_id in self._pending_segmentations:
                self.on_segmentation_source_load_failed(database_id, "Source image could not be loaded.")

    def _get_dependent_objects(self, object_id: str) -> None:
        dependent_objects = []
        for obj in self.object_logics.values():
            if obj.input_id == object_id:
                dependent_objects += [obj._id, *self._get_dependent_objects(obj._id)]
        return dependent_objects

    def _remove_dependent_objects(self, object_id: str) -> None:
        for obj_id in self._get_dependent_objects(object_id):
            self._remove_object_from_views(obj_id, is_dependent=True)
            self._remove_object(obj_id)

    def _add_object_to_views(self, object_logic: SceneObjectLogic) -> None:
        self._get_object_handler(object_logic).add_object_to_views(object_logic)
        object_logic.set_loading_status(False)
        object_logic.set_icon()
        self.scene.gui.expanded_object = object_logic._id

        self.object_logics[object_logic._id] = object_logic

    def _add_segment(self, seg_filter_logic_id: str) -> None:
        seg_filter_logic = self.object_logics.get(seg_filter_logic_id)
        if not isinstance(seg_filter_logic, SegmentationFilterLogic):
            return
        self.segmentation_handler.add_segment_to_labelmap(seg_filter_logic)

    def _delete_segment(self, seg_filter_logic_id: str, deleted_segment_id: str) -> None:
        seg_filter_logic = self.object_logics.get(seg_filter_logic_id)
        if not isinstance(seg_filter_logic, SegmentationFilterLogic):
            return
        self.segmentation_handler.delete_segment_from_labelmap(seg_filter_logic, deleted_segment_id)

    def _select_segment(self, seg_filter_logic_id: str, selected_segment_id: str) -> None:
        seg_filter_logic = self.object_logics.get(seg_filter_logic_id)
        if not isinstance(seg_filter_logic, SegmentationFilterLogic):
            return
        self.segmentation_handler.select_segment_in_labelmap(seg_filter_logic, selected_segment_id)

    def add_object(self, scene_object: SceneObject) -> None:
        scene_object.gui = SceneObjectGUI(self.server)
        if scene_object in self.scene.objects or scene_object._id in self._pending_segmentation_objects:
            logger.debug(f"Scene object {scene_object._id} already exists.")
            return
        # Keep segmentation items out of the visible scene until they are restored as filter objects.
        if self._get_segmentation_metadata(scene_object) is not None:
            self._pending_segmentation_objects[scene_object._id] = scene_object
            self.object_added(scene_object._id)
            return
        self.scene.objects = [*self.scene.objects, scene_object]
        self.object_added(scene_object._id)

    def _get_segmentation_metadata(self, scene_object: SceneObject) -> dict[str, Any] | None:
        metadata = scene_object.metadata.meta if scene_object.metadata else None
        if not isinstance(metadata, dict):
            return None
        segmentation = metadata.get("segmentation")
        if not isinstance(segmentation, dict):
            return None
        segments = segmentation.get("segments")
        if not isinstance(segments, list):
            return None
        return segmentation

    def _find_volume_logic_by_database_id(self, database_id: str) -> VolumeObjectLogic | None:
        for logic in self.object_logics.values():
            if (
                isinstance(logic, VolumeObjectLogic)
                and not isinstance(logic, SegmentationFilterLogic)
                and logic.source_database_id == database_id
            ):
                return logic
        return None

    def _get_loaded_source_volumes(self) -> list[VolumeObjectLogic]:
        return [
            logic
            for logic in self.object_logics.values()
            if isinstance(logic, VolumeObjectLogic)
            and not isinstance(logic, SegmentationFilterLogic)
            and logic.object_data is not None
        ]

    def _is_same_image_geometry(self, a: vtkImageData, b: vtkImageData) -> bool:
        # Hard requirement: same voxel grid dimensions.
        if tuple(a.GetDimensions()) != tuple(b.GetDimensions()):
            return False

        # Warn on float metadata drift but allow restore when dimensions match.
        tol = 1e-2
        def _max_diff(xs, ys):
            return max((abs(float(x) - float(y)) for x, y in zip(xs, ys, strict=False)), default=0.0)

        origin_diff = _max_diff(a.GetOrigin(), b.GetOrigin())
        spacing_diff = _max_diff(a.GetSpacing(), b.GetSpacing())
        dir_diff = _max_diff(a.GetDirectionMatrix().GetData(), b.GetDirectionMatrix().GetData())
        if max(origin_diff, spacing_diff, dir_diff) > tol:
            logger.warning(
                "Segmentation geometry float mismatch (dims match, restoring anyway): origin_diff=%s spacing_diff=%s dir_diff=%s",
                origin_diff,
                spacing_diff,
                dir_diff,
            )
        return True

    def _rebuild_segmentation_segments(self, seg_filter_logic: SegmentationFilterLogic, segments_data: list[dict[str, Any]]) -> None:
        rebuilt = []
        for seg in segments_data:
            if not isinstance(seg, dict):
                continue
            value = int(seg.get("value", 0))
            if value <= 0:
                continue
            segment = SegmentProperties(
                self.server,
                name=str(seg.get("name", f"Segment_{value}")),
                value=value,
                display=SegmentDisplay(self.server, color=str(seg.get("color", "#ff0000")), is_visible=bool(seg.get("is_visible", True))),
            )
            rebuilt.append(segment)
        seg_filter_logic.scene_object_filter.segments = rebuilt
        seg_filter_logic.update_next_segment_id()

    def _attach_segmentation_watchers(self, seg_filter_logic: SegmentationFilterLogic) -> None:
        for segment in seg_filter_logic.segments:
            segment.display.watch(("color",), self.segmentation_handler._display_handler.update_segment_color(seg_filter_logic, segment))
            segment.display.watch(("is_visible",), self.segmentation_handler._display_handler.update_segment_visibility(seg_filter_logic, segment))

    def _restore_segmentation_from_file(
        self,
        file_path: str,
        object_id: str,
        source_logic: VolumeObjectLogic,
        segmentation_meta: dict[str, Any],
    ) -> None:
        loaded_labelmap = load_volume(file_path)
        if loaded_labelmap is None:
            raise ValueError("Segmentation file could not be loaded")
        self._restore_segmentation_from_labelmap(
            loaded_labelmap, object_id, source_logic, segmentation_meta, source_file_name=Path(file_path).name
        )

    def _restore_segmentation_from_labelmap(
        self,
        loaded_labelmap: Any,
        object_id: str,
        source_logic: VolumeObjectLogic,
        segmentation_meta: dict[str, Any],
        *,
        source_file_name: str | None = None,
    ) -> None:
        scene_object = next((obj for obj in self.scene.objects if obj._id == object_id), None)
        if scene_object is None:
            scene_object = self._pending_segmentation_objects.get(object_id)
        if scene_object is None:
            self.object_removed(object_id, None)
            return

        source_scene_object = get_instance(source_logic._id)
        if not isinstance(source_scene_object, SceneObject):
            self._notify("Could not restore segmentation: source image is invalid.", "error")
            self._remove_object(object_id)
            return

        # Build filter logic attached to the selected source volume
        scene_object.filter_type = FilterType.SEGMENTATION
        scene_object.name = scene_object.name or "Segmentation"
        seg_filter_logic = SegmentationFilterLogic(
            original_logic=source_logic,
            server=self.server,
            scene_object=scene_object,
        )
        # Keep own Girder item id (for overwrite/save); store source image reference separately.
        seg_filter_logic.source_file_name = source_file_name or scene_object.name or "segmentation.mha"
        seg_filter_logic.input_id = source_logic._id
        seg_filter_logic.source_image_database_id = source_logic.source_database_id

        if not self._is_same_image_geometry(loaded_labelmap, source_logic.object_data):
            raise ValueError(
                f"Segmentation dimensions do not match the selected source image "
                f"(seg={tuple(loaded_labelmap.GetDimensions())}, source={tuple(source_logic.object_data.GetDimensions())})"
            )

        seg_filter_logic.object_data = loaded_labelmap
        segments_data = segmentation_meta.get("segments", [])
        self._rebuild_segmentation_segments(seg_filter_logic, segments_data)

        # Register and wire UI/VTK behavior
        self.segmentation_handler.add_object_to_views(seg_filter_logic)
        self._attach_segmentation_watchers(seg_filter_logic)
        seg_filter_logic.set_loading_status(False)
        seg_filter_logic.set_icon()
        # Add to visible scene now that it is a fully-formed segmentation object.
        self._pending_segmentation_objects.pop(object_id, None)
        if scene_object not in self.scene.objects:
            self.scene.objects = [*self.scene.objects, scene_object]
        self.scene.gui.expanded_object = seg_filter_logic._id
        self.object_logics[seg_filter_logic._id] = seg_filter_logic

        # Keep metadata on scene object for transparency; select last segment if any
        self.segmentation_handler.select_segment_in_labelmap(seg_filter_logic)
        self._notify(f"Segmentation restored on '{source_scene_object.name}'.", "success")

    def _show_source_picker(self, segmentation_object_id: str) -> None:
        volumes = self._get_loaded_source_volumes()
        if not volumes:
            self._notify("Load a source image first, then open the segmentation again.", "warning")
            self._remove_pending_for_object(segmentation_object_id)
            self._remove_object(segmentation_object_id)
            return
        if self.data.source_picker_dialog_visible:
            return
        scene_object = get_instance(segmentation_object_id)
        self.data.source_picker_volume_items = [
            {"title": get_instance(logic._id).name, "value": logic._id}
            for logic in volumes
            if isinstance(get_instance(logic._id), SceneObject)
        ]
        self.data.source_picker_segmentation_object_id = segmentation_object_id
        self.data.source_picker_segmentation_name = scene_object.name if isinstance(scene_object, SceneObject) else ""
        self.data.source_picker_volume_id = self.data.source_picker_volume_items[0]["value"] if self.data.source_picker_volume_items else None
        self.data.source_picker_dialog_visible = True

    def _make_pending_restore(self, file_path: str, object_id: str, segmentation_meta: dict[str, Any]) -> PendingSegmentationRestore:
        loaded_labelmap = load_volume(file_path)
        if loaded_labelmap is None:
            raise ValueError("Segmentation file could not be loaded")
        dims = tuple(loaded_labelmap.GetDimensions())
        if dims[0] <= 1 and dims[1] <= 1 and dims[2] <= 1:
            raise ValueError(f"Segmentation file is invalid (dims={dims})")
        return PendingSegmentationRestore(
            object_id=object_id,
            labelmap=loaded_labelmap,
            file_name=Path(file_path).name,
            segmentation_meta=segmentation_meta,
        )

    def _queue_pending(self, key: str, pending: PendingSegmentationRestore) -> None:
        self._pending_segmentations.setdefault(key, []).append(pending)

    def _remove_pending_for_object(self, object_id: str) -> None:
        for key, plist in list(self._pending_segmentations.items()):
            remaining = [p for p in plist if p.object_id != object_id]
            if remaining:
                self._pending_segmentations[key] = remaining
            else:
                self._pending_segmentations.pop(key, None)

    def _find_pending_for_object(self, object_id: str) -> tuple[str, PendingSegmentationRestore] | tuple[None, None]:
        for key, plist in self._pending_segmentations.items():
            for pending in plist:
                if pending.object_id == object_id:
                    return key, pending
        return None, None

    def _pending_items(self, key: str) -> list[PendingSegmentationRestore]:
        return list(self._pending_segmentations.get(key, []))

    def _pop_pending_items(self, key: str) -> list[PendingSegmentationRestore]:
        return self._pending_segmentations.pop(key, [])

    def _restore_pending_item(self, pending: PendingSegmentationRestore, source_logic: VolumeObjectLogic) -> None:
        self._restore_segmentation_from_labelmap(
            pending.labelmap,
            pending.object_id,
            source_logic,
            pending.segmentation_meta,
            source_file_name=pending.file_name,
        )

    def _queue_or_restore_segmentation(self, file_path: str, object_id: str, segmentation_meta: dict[str, Any]) -> None:
        source_item_id = segmentation_meta.get("source_item_id")
        pending = self._make_pending_restore(file_path, object_id, segmentation_meta)

        if isinstance(source_item_id, str) and source_item_id:
            source_logic = self._find_volume_logic_by_database_id(source_item_id)
            if source_logic is not None:
                self._restore_pending_item(pending, source_logic)
                return

            # If user already has volumes loaded, let them choose the source.
            # If scene is empty, try auto-loading the referenced source from Girder.
            if self._get_loaded_source_volumes():
                self._queue_pending(MANUAL_SEGMENTATION_SOURCE_KEY, pending)
                self._notify("Select a source image to attach this segmentation.", "warning")
                self._show_source_picker(object_id)
                return

            self._queue_pending(source_item_id, pending)
            self._notify("Loading source image for segmentation...", "info")
            self.segmentation_source_load_requested(source_item_id)
            return

        # No source reference: require a loaded source image, then show picker.
        if not self._get_loaded_source_volumes():
            self._notify("Load a source image first, then open this segmentation.", "warning")
            self._remove_object(object_id)
            return

        self._queue_pending(MANUAL_SEGMENTATION_SOURCE_KEY, pending)
        self._notify("Select a source image to attach this segmentation.", "warning")
        self._show_source_picker(object_id)

    def _on_source_picker_confirmed(self) -> None:
        segmentation_object_id = self.data.source_picker_segmentation_object_id
        source_volume_id = self.data.source_picker_volume_id
        self.data.source_picker_dialog_visible = False
        self.data.source_picker_segmentation_name = ""
        if not segmentation_object_id or not source_volume_id:
            self._show_next_pending_picker()
            return
        source_logic = self.object_logics.get(source_volume_id)
        if not isinstance(source_logic, VolumeObjectLogic) or isinstance(source_logic, SegmentationFilterLogic):
            self._notify("Selected source image is not a valid volume.", "error")
            self._remove_pending_for_object(segmentation_object_id)
            self._remove_object(segmentation_object_id)
            self._show_next_pending_picker()
            return

        _key, pending = self._find_pending_for_object(segmentation_object_id)
        if pending is None:
            self._notify("Segmentation data to restore was not found.", "error")
            self._remove_object(segmentation_object_id)
            self._show_next_pending_picker()
            return

        try:
            self._restore_pending_item(pending, source_logic)
            self._remove_pending_for_object(segmentation_object_id)
        except Exception as e:
            self._notify(f"Could not restore segmentation: {e}", "error")
            self._remove_pending_for_object(segmentation_object_id)
            self._remove_object(segmentation_object_id)
        finally:
            self._show_next_pending_picker()

    def _on_source_picker_canceled(self) -> None:
        segmentation_object_id = self.data.source_picker_segmentation_object_id
        self.data.source_picker_dialog_visible = False
        self.data.source_picker_segmentation_name = ""
        if segmentation_object_id:
            self._remove_pending_for_object(segmentation_object_id)
            self._remove_object(segmentation_object_id)
        self._show_next_pending_picker()

    def _show_next_pending_picker(self) -> None:
        if self.data.source_picker_dialog_visible:
            return
        manual_items = self._pending_items(MANUAL_SEGMENTATION_SOURCE_KEY)
        if not manual_items:
            return
        if not self._get_loaded_source_volumes():
            # No source to attach to; discard pending items.
            for pending in manual_items:
                self._remove_pending_for_object(pending.object_id)
                self._remove_object(pending.object_id)
            self._notify("Load a source image first, then open the segmentation again.", "warning")
            return
        self._show_source_picker(manual_items[0].object_id)

    def _try_restore_pending_for_source(self, source_database_id: str | None) -> None:
        pending_items = self._pop_pending_items(source_database_id) if source_database_id else []
        if not pending_items:
            return
        source_logic = self._find_volume_logic_by_database_id(source_database_id)
        if source_logic is None:
            for pending in pending_items:
                self._queue_pending(source_database_id, pending)
            self.on_segmentation_source_load_failed(source_database_id, "Source image could not be attached.")
            return
        for pending in pending_items:
            try:
                self._restore_pending_item(pending, source_logic)
            except Exception as e:
                self._notify(f"Could not restore segmentation: {e}", "error")
                self._remove_pending_for_object(pending.object_id)
                self._remove_object(pending.object_id)

    def on_segmentation_source_load_failed(self, source_item_id: str, reason: str) -> None:
        pending_items = self._pop_pending_items(source_item_id)
        if not pending_items:
            return
        # Per requested behavior: do not keep broken/pending segmentation objects.
        for pending in pending_items:
            self._remove_pending_for_object(pending.object_id)
            self._remove_object(pending.object_id)
        self._notify(
            f"{reason} Load a source image first, then open the segmentation again.",
            "warning",
        )

    def add_file_object_to_views(self, file_path: str, object_id: str) -> None:
        # Check that object has been created
        scene_object: SceneObject = next((obj for obj in self.scene.objects if obj._id == object_id), None)
        if scene_object is None:
            scene_object = self._pending_segmentation_objects.get(object_id)
        if scene_object is None:
            self.object_removed(object_id, None)
            return

        segmentation_meta = self._get_segmentation_metadata(scene_object)
        if segmentation_meta is not None:
            try:
                self._queue_or_restore_segmentation(file_path, object_id, segmentation_meta)
            except Exception as e:
                self._notify(f"Could not restore segmentation: {e}", "error")
                self._remove_object(object_id)
            return

        object_logic = self._create_file_object_logic(file_path, scene_object)
        object_logic.source_file_name = Path(file_path).name
        object_logic.load_object_data(file_path)

        self._add_object_to_views(object_logic)
        # If this volume was a source image for a pending segmentation, restore it now.
        self._try_restore_pending_for_source(object_logic.source_database_id)

    def add_filter_object_to_views(self, input_object_id: str, filter_type: FilterType) -> None:
        input_object_logic = self.object_logics.get(input_object_id)
        if input_object_logic is None:
            return

        filter_object_logic = self._create_filter_object_logic(input_object_logic, filter_type)

        self._add_object_to_views(filter_object_logic)

    def remove_object(self, object_id: str) -> None:
        self._remove_dependent_objects(object_id)
        self._remove_object_from_views(object_id)
        self._remove_object(object_id)

    def toggle_object_visibility(self, object_id: str) -> None:
        object_logic = self.object_logics.get(object_id)
        if object_logic is None:
            return

        self._get_object_handler(object_logic).set_object_visibility(object_logic, not object_logic.is_visible)

    def toggle_object_overlay(self, object_id: str) -> None:
        object_logic = self.object_logics.get(object_id)
        if object_logic is None or not isinstance(object_logic, VolumeObjectLogic):
            return

        self.volume_handler.toggle_object_overlay(object_logic)

    def _notify(self, message: str, color: str) -> None:
        self.data.notification_message = message
        self.data.notification_color = color
        self.data.is_notification_visible = True

    def _set_object_saving(self, object_id: str, saving: bool) -> None:
        scene_object = next((obj for obj in self.scene.objects if obj._id == object_id), None)
        if scene_object is not None:
            scene_object.gui.saving = saving

    def _show_save_dialog(self, object_id: str) -> None:
        object_logic = self.object_logics.get(object_id)
        base_name = object_logic.scene_object.name
        # Remove file extension
        if "." in base_name:
            base_name = base_name.rsplit(".", 1)[0]

        self.data.save_dialog_filename = base_name
        self.data.save_dialog_folder_id = None
        # Set default folder (source folder if available)
        if object_logic.source_database_id:
            # Get folder from source item
            try:
                client = self.girder_client
                item = client.getItem(object_logic.source_database_id)
                folder_id = item.get("folderId")
                if folder_id:
                    self.data.save_dialog_folder_name = client.getFolder(folder_id).get("name")
                    self.data.save_dialog_folder_id = folder_id
                else:
                    logger.warning(f"Item {object_logic.source_database_id} has no folderId")
            except Exception as e:
                logger.exception(f"Could not get folder for source item {object_logic.source_database_id}: {e}")
        else:
            logger.debug(f"No source_database_id for object {object_id}")

        # Initialize folder dialog location to current browser location
        self.data.folder_dialog_location = None
        if self.data.save_dialog_folder_id:
            self.data.folder_dialog_location = {"_id": self.data.save_dialog_folder_id, "_modelType": "folder"}

        self.data.save_dialog_object_id = object_id
        # Default to overwrite for segmentations (common case: update existing saved segmentation).
        from .filters.segmentation_filter_logic import SegmentationFilterLogic as _Seg
        self.data.save_dialog_overwrite = isinstance(object_logic, _Seg)
        self.data.save_dialog_visible = True

    def _confirm_save(self) -> None:
        object_id = self.data.save_dialog_object_id
        folder_id = self.data.save_dialog_folder_id
        self.data.save_dialog_visible = False
        self._set_object_saving(object_id, True)
        self.object_save_requested(object_id, folder_id, self.data.save_dialog_filename, self.data.save_dialog_overwrite)

    def _on_folder_selected(self, location: dict[str, Any]) -> None:
        if not location or location.get("_modelType") != "folder":
            return

        folder_id = location.get("_id")
        if not folder_id:
            return

        try:
            folder = self.girder_client.getFolder(folder_id)
            self.data.save_dialog_folder_name = folder["name"]
            self.data.save_dialog_folder_id = folder_id
            # Close the dialog and reset its navigation state.
            self.data.folder_dialog_visible = False
            self.data.folder_dialog_location = None
        except Exception:
            logger.exception(f"Could not select Girder folder {folder_id}")

    def _on_folder_dialog_visibility_changed(self, visible: bool) -> None:
        if not visible:
            self.data.folder_dialog_location = None
            return

        # Use the currently selected save folder
        if self.data.save_dialog_folder_id:
            self.data.folder_dialog_location = {"_id": self.data.save_dialog_folder_id, "_modelType": "folder"}

    def _save_object(self, object_id: str) -> None:
        object_logic = self.object_logics.get(object_id)
        if object_logic is None or object_logic.object_data is None:
            return

        if object_logic.scene_object.gui.saving:
            logger.debug(f"Scene object {object_id} is already being saved.")
            return

        self._set_object_saving(object_id, True)
        self.object_save_requested(object_id)

    def on_object_saved(self, object_id: str, file_name: str) -> None:
        self._set_object_saving(object_id, False)
        object_logic = self.object_logics.get(object_id)
        dims = ""
        if object_logic and object_logic.object_data is not None:
            try:
                dims = f" dims={tuple(object_logic.object_data.GetDimensions())}"
            except Exception:
                pass
        self._notify(f"Saved to Girder as {file_name}{dims}", "success")

    def on_object_save_failed(self, object_id: str, reason: str) -> None:
        self._set_object_saving(object_id, False)
        self._notify(f"Could not save to Girder: {reason}", "error")

    def clear_scene(self):
        object_ids = [obj._id for obj in self.scene.objects]
        for object_id in object_ids:
            self.remove_object(object_id)

    def _clear_scene_on_client_connected(self):
        self.clear_scene()

    def set_ui(self, ui: SceneUI):
        ui.delete_clicked.connect(self.remove_object)
        ui.load_canceled.connect(self._cancel_load)
        ui.filter_clicked.connect(self.add_filter_object_to_views)
        ui.visibility_clicked.connect(self.toggle_object_visibility)
        ui.overlay_clicked.connect(self.toggle_object_overlay)
        ui.save_clicked.connect(self._show_save_dialog)
        ui.save_confirmed.connect(self._confirm_save)
        ui.folder_selected.connect(self._on_folder_selected)
        ui.add_segment_clicked.connect(self._add_segment)
        ui.delete_segment_clicked.connect(self._delete_segment)
        ui.segment_clicked.connect(self._select_segment)
        ui.source_picker_confirmed.connect(self._on_source_picker_confirmed)
        ui.source_picker_canceled.connect(self._on_source_picker_canceled)
