bl_info = {
    "name": "Super Overlapper",
    "author": "Venkatesh Sanku",
    "version": (6, 0, 0),
    "blender": (4, 4, 0),
    "location": "View3D > Sidebar (N) > Overlapper",
    "description": (
        "Cascading overlap / follow-through for object and bone chains. "
        "Delay + spring solvers, wind, additive NLA layer, persistent restore."
    ),
    "category": "Animation",
}

# ============================================================================
# Super Overlapper 6.0
#
# Pipeline:
#   1. Gather controls -> build chains (real hierarchy, or flat name-sorted).
#   2. ONE frame_set pass samples world matrices + local basis channels.
#   3. Solve root -> tip. Each link sees its ancestors' *overlapped* motion
#      (cascade), so overlap compounds down the chain instead of being
#      double-counted.
#   4. Write: direct keys (with undo-safe backup stored on the ID) or an
#      additive Combine NLA layer whose strip influence = overlap amount.
# ============================================================================

import json
import math
import re

import bpy
from mathutils import Matrix, Quaternion, Vector

TRACK_BASE = "SuperOverlapper_Base"
TRACK_LAYER = "SuperOverlapper_Layer"
TRACK_REST = "SuperOverlapper_Rest"
BACKUP_KEY = "_super_overlapper_backup"
STATIC_KEY = "_super_overlapper_static"
CREATED_KEY = "_super_overlapper_created_action"
DEBUG_COLL = "SuperOverlapper_Debug"
DEBUG_PREFIX = "SOVL_"
SET_NAME = "SuperOverlapperSet"

EULER_ORDERS = {"XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX"}
AXIS_VECTORS = {
    "X": Vector((1, 0, 0)), "Y": Vector((0, 1, 0)), "Z": Vector((0, 0, 1)),
    "NEG_X": Vector((-1, 0, 0)), "NEG_Y": Vector((0, -1, 0)), "NEG_Z": Vector((0, 0, -1)),
}

try:
    from bpy_extras import anim_utils as _anim_utils
except ImportError:  # pragma: no cover
    _anim_utils = None

_HAS_SLOTS = _anim_utils is not None and hasattr(_anim_utils, "action_get_channelbag_for_slot")


# ============================================================================
# Action / channelbag access (Blender 4.4+ slotted actions, legacy fallback)
# ============================================================================

def get_channelbag(action, slot):
    if action is None:
        return None
    if _HAS_SLOTS:
        if slot is None:
            return None
        return _anim_utils.action_get_channelbag_for_slot(action, slot)
    return action


def active_channelbag(id_obj):
    anim = id_obj.animation_data
    if anim is None or anim.action is None:
        return None
    return get_channelbag(anim.action, getattr(anim, "action_slot", None))


def find_fcurve(cb, path, index):
    if cb is None:
        return None
    return cb.fcurves.find(path, index=index)


def ensure_action(id_obj, name=None):
    anim = id_obj.animation_data or id_obj.animation_data_create()
    if anim.action is None:
        anim.action = bpy.data.actions.new(name or f"{id_obj.name}Action")
    return anim.action


def ensure_fcurve(id_obj, action, path, index, group=""):
    if hasattr(action, "fcurve_ensure_for_datablock"):
        return action.fcurve_ensure_for_datablock(id_obj, path, index=index, group_name=group)
    fc = action.fcurves.find(path, index=index)  # legacy (< 4.4)
    return fc or action.fcurves.new(path, index=index, action_group=group)


def group_for_path(path):
    m = re.match(r'pose\.bones\["((?:[^"\\]|\\.)*)"\]', path)
    if m:
        return m.group(1).replace('\\"', '"').replace("\\\\", "\\")
    return "Object Transforms"


def is_channel_animated(id_obj, path, index):
    """True if any action feeding this ID (active or NLA, excluding our layer) animates the channel."""
    anim = id_obj.animation_data
    if anim is None:
        return False
    if find_fcurve(active_channelbag(id_obj), path, index) is not None:
        return True
    for track in anim.nla_tracks:
        if track.name == TRACK_LAYER or track.mute:
            continue
        for strip in track.strips:
            if strip.action is None or strip.mute:
                continue
            cb = get_channelbag(strip.action, getattr(strip, "action_slot", None))
            if find_fcurve(cb, path, index) is not None:
                return True
    return False


# ============================================================================
# Keyframe snapshot / fast write
# ============================================================================

def _interp_values():
    items = bpy.types.Keyframe.bl_rna.properties["interpolation"].enum_items
    return {i.identifier: i.value for i in items}


def snapshot_key(kp):
    return [
        kp.co.x, kp.co.y,
        kp.handle_left.x, kp.handle_left.y,
        kp.handle_right.x, kp.handle_right.y,
        kp.interpolation, kp.handle_left_type, kp.handle_right_type, kp.easing,
    ]


def snapshot_fcurve(fc):
    return {
        "extrap": fc.extrapolation,
        "keys": [snapshot_key(kp) for kp in fc.keyframe_points],
    }


def _apply_key_extras(kp, k):
    kp.handle_left_type = k[7]
    kp.handle_right_type = k[8]
    kp.easing = k[9]
    kp.handle_left = (k[2], k[3])
    kp.handle_right = (k[4], k[5])


def write_keys(fc, frames, values, kept=()):
    """Replace all keys on fc with `kept` snapshots + LINEAR samples. Uses foreach_set (fast)."""
    interp = _interp_values()
    lo = frames[0] if frames else 0.0
    before = [k for k in kept if k[0] < lo]
    after = [k for k in kept if k[0] >= lo]
    kps = fc.keyframe_points
    kps.clear()
    total = len(before) + len(frames) + len(after)
    if total == 0:
        fc.update()
        return
    kps.add(total)
    co, ip = [], []
    for k in before:
        co += (k[0], k[1]); ip.append(interp[k[6]])
    lin = interp["LINEAR"]
    for f, v in zip(frames, values):
        co += (float(f), float(v)); ip.append(lin)
    for k in after:
        co += (k[0], k[1]); ip.append(interp[k[6]])
    kps.foreach_set("co", co)
    kps.foreach_set("interpolation", ip)
    offset_after = len(before) + len(frames)
    for i, k in enumerate(before):
        _apply_key_extras(kps[i], k)
    for i, k in enumerate(after):
        _apply_key_extras(kps[offset_after + i], k)
    fc.update()


def write_range(fc, frames, values, keep_outside=True):
    kept = []
    if keep_outside and frames:
        lo, hi = frames[0] - 1e-3, frames[-1] + 1e-3
        kept = [snapshot_key(kp) for kp in fc.keyframe_points if kp.co.x < lo or kp.co.x > hi]
    write_keys(fc, frames, values, kept)


def apply_snapshot(fc, snap):
    write_keys(fc, [], [], snap["keys"])
    fc.extrapolation = snap["extrap"]
    fc.update()


def decimate(frames, values, tol):
    """Drop samples reproducible by linear interpolation within tol (keys are LINEAR)."""
    n = len(values)
    if tol <= 0.0 or n < 3:
        return frames, values
    keep = [0]
    a = 0
    max_span = 256
    while a < n - 1:
        b = a + 1
        best = b
        while b < n and b - a <= max_span:
            fa, fb, va, vb = frames[a], frames[b], values[a], values[b]
            ok = True
            for j in range(a + 1, b):
                u = (frames[j] - fa) / (fb - fa)
                if abs(va + (vb - va) * u - values[j]) > tol:
                    ok = False
                    break
            if not ok:
                break
            best = b
            b += 1
        keep.append(best)
        a = best
    return [frames[i] for i in keep], [values[i] for i in keep]


# ============================================================================
# Direct-bake backup (stored as JSON on the ID -> survives undo/save/reload)
# ============================================================================

def _chan_key(path, index):
    return f"{index}|{path}"


def backup_load(id_obj):
    raw = id_obj.get(BACKUP_KEY)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def backup_save(id_obj, data):
    if data:
        id_obj[BACKUP_KEY] = json.dumps(data)
    elif BACKUP_KEY in id_obj:
        del id_obj[BACKUP_KEY]


def _json_prop_load(id_obj, key):
    raw = id_obj.get(key)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def _json_prop_save(id_obj, key, data):
    if data:
        id_obj[key] = json.dumps(data)
    elif key in id_obj:
        del id_obj[key]


def record_statics(id_obj, channels):
    """Remember un-animated property values so restore can put them back."""
    data = _json_prop_load(id_obj, STATIC_KEY)
    for path, index in channels:
        key = _chan_key(path, index)
        if key in data:
            continue
        try:
            data[key] = float(id_obj.path_resolve(path)[index])
        except (ValueError, TypeError, IndexError, AttributeError):
            pass
    _json_prop_save(id_obj, STATIC_KEY, data)


def restore_statics(id_obj, predicate=None):
    data = _json_prop_load(id_obj, STATIC_KEY)
    if not data:
        return
    remaining = {}
    for key, value in data.items():
        index, path = key.split("|", 1)
        if predicate is not None and not predicate(path):
            remaining[key] = value
            continue
        try:
            id_obj.path_resolve(path)[int(index)] = value
        except (ValueError, TypeError, IndexError, AttributeError):
            pass
    _json_prop_save(id_obj, STATIC_KEY, remaining)


def _drop_created_action(id_obj):
    name = id_obj.get(CREATED_KEY)
    if not name:
        return
    anim = id_obj.animation_data
    if BACKUP_KEY in id_obj:
        return  # other channels still baked
    del id_obj[CREATED_KEY]
    if anim is None or anim.action is None or anim.action.name != name:
        return
    cb = active_channelbag(id_obj)
    if cb is not None and len(cb.fcurves) > 0:
        return
    act = anim.action
    anim.action = None
    if act.users == 0:
        bpy.data.actions.remove(act)


def restore_direct(id_obj, predicate=None):
    """Restore backed-up channels (all, or those whose data_path matches predicate)."""
    data = backup_load(id_obj)
    if not data:
        return 0
    remaining, restored = {}, 0
    for key, snap in data.items():
        index, path = key.split("|", 1)
        index = int(index)
        if predicate is not None and not predicate(path):
            remaining[key] = snap
            continue
        if snap is None:
            cb = active_channelbag(id_obj)
            fc = find_fcurve(cb, path, index)
            if fc is not None:
                cb.fcurves.remove(fc)
        else:
            act = ensure_action(id_obj)
            fc = ensure_fcurve(id_obj, act, path, index, group_for_path(path))
            apply_snapshot(fc, snap)
        restored += 1
    backup_save(id_obj, remaining)
    restore_statics(id_obj, predicate)
    _drop_created_action(id_obj)
    return restored


# ============================================================================
# NLA layer
# ============================================================================

def push_base_to_nla(id_obj, frame_start, frame_end):
    anim = id_obj.animation_data
    if anim is None or anim.action is None:
        return None
    action = anim.action
    slot = getattr(anim, "action_slot", None)
    a0, a1 = action.frame_range
    s0 = float(math.floor(min(a0, frame_start)))
    s1 = float(math.ceil(max(a1, frame_end, s0 + 1.0)))

    track = anim.nla_tracks.new()
    track.name = TRACK_BASE
    strip = track.strips.new(action.name, int(s0), action)
    if slot is not None:
        try:
            strip.action_slot = slot
        except (AttributeError, TypeError, RuntimeError):
            pass
    # 1:1 time mapping over the union of action + bake range, so Cycles
    # modifiers / extrapolation keep working inside the bake range.
    strip.use_sync_length = False
    strip.scale = 1.0
    strip.repeat = 1.0
    strip.action_frame_end = s1
    strip.action_frame_start = s0
    strip.frame_end = s1
    strip.frame_start = s0
    for attr, src, fallback in (
        ("blend_type", "action_blend_type", "REPLACE"),
        ("influence", "action_influence", 1.0),
        ("extrapolation", "action_extrapolation", "HOLD"),
    ):
        try:
            setattr(strip, attr, getattr(anim, src))
        except (AttributeError, TypeError, RuntimeError):
            setattr(strip, attr, fallback)
    strip.use_auto_blend = False
    strip.blend_in = strip.blend_out = 0.0
    anim.action = None
    return strip


def layer_strip(id_obj):
    anim = id_obj.animation_data
    if anim is None:
        return None
    track = anim.nla_tracks.get(TRACK_LAYER)
    if track is None or not track.strips:
        return None
    return track.strips[0]


def restore_layer(id_obj, predicate=None):
    """Remove our layer channels (matching predicate) and un-push the base when the layer is empty."""
    anim = id_obj.animation_data
    if anim is None:
        return False
    base_track = anim.nla_tracks.get(TRACK_BASE)
    layer_track = anim.nla_tracks.get(TRACK_LAYER)
    rest_track = anim.nla_tracks.get(TRACK_REST)
    if base_track is None and layer_track is None and rest_track is None:
        return False

    _strip_channels(anim, TRACK_REST, predicate)
    restore_statics(id_obj, predicate)
    layer_action = None
    if layer_track is not None and layer_track.strips:
        strip = layer_track.strips[0]
        layer_action = strip.action
        if predicate is not None and layer_action is not None:
            cb = get_channelbag(layer_action, getattr(strip, "action_slot", None))
            if cb is not None:
                for fc in [fc for fc in cb.fcurves if predicate(fc.data_path)]:
                    cb.fcurves.remove(fc)
                if len(cb.fcurves) > 0:
                    return True  # other chains still live on this layer

    if layer_track is not None:
        anim.nla_tracks.remove(layer_track)
    if layer_action is not None and layer_action.users == 0:
        bpy.data.actions.remove(layer_action)

    if base_track is not None:
        if base_track.strips and anim.action is None:
            bs = base_track.strips[0]
            anim.action = bs.action
            slot = getattr(bs, "action_slot", None)
            if slot is not None:
                try:
                    anim.action_slot = slot
                except (AttributeError, TypeError, RuntimeError):
                    pass
            anim.nla_tracks.remove(base_track)
        elif not base_track.strips:
            anim.nla_tracks.remove(base_track)
    return True


def _strip_channels(anim, track_name, predicate):
    """Remove matching channels from the action on `track_name`; drop track + action when empty."""
    track = anim.nla_tracks.get(track_name)
    if track is None:
        return
    strip = track.strips[0] if track.strips else None
    action = strip.action if strip is not None else None
    if action is not None and predicate is not None:
        cb = get_channelbag(action, getattr(strip, "action_slot", None))
        if cb is not None:
            for fc in [fc for fc in cb.fcurves if predicate(fc.data_path)]:
                cb.fcurves.remove(fc)
            if len(cb.fcurves) > 0:
                return
    anim.nla_tracks.remove(track)
    if action is not None and action.users == 0:
        bpy.data.actions.remove(action)


def _with_temp_action(id_obj, action, slot, fn):
    """Assign `action` as active (to use fcurve_ensure_for_datablock), run fn, restore. Returns new slot."""
    anim = id_obj.animation_data
    prev_action = anim.action
    prev_slot = getattr(anim, "action_slot", None)
    anim.action = action
    if slot is not None:
        try:
            anim.action_slot = slot
        except (AttributeError, TypeError, RuntimeError):
            pass
    try:
        fn()
        return getattr(anim, "action_slot", None)
    finally:
        anim.action = prev_action
        if prev_action is not None and prev_slot is not None:
            try:
                anim.action_slot = prev_slot
            except (AttributeError, TypeError, RuntimeError):
                pass


def _make_strip(anim, track_name, name, action, slot, start, blend, extrapolation, influence=1.0, live=False):
    old = anim.nla_tracks.get(track_name)
    if old is not None:
        anim.nla_tracks.remove(old)
    track = anim.nla_tracks.new()
    track.name = track_name
    strip = track.strips.new(name, int(start), action)
    if slot is not None:
        try:
            strip.action_slot = slot
        except (AttributeError, TypeError, RuntimeError):
            pass
    strip.blend_type = blend
    strip.extrapolation = extrapolation
    strip.use_auto_blend = False
    strip.blend_in = strip.blend_out = 0.0
    if live:
        # NLA ignores strip.influence unless animated influence is on. An
        # empty influence F-curve makes the slider drive it live (and the
        # user can still key it).
        strip.use_animated_influence = True
        for fc in strip.fcurves:
            if fc.data_path == "influence":
                fc.keyframe_points.clear()
    else:
        strip.use_animated_influence = False
    strip.influence = influence
    return strip


def add_rest_channels(id_obj, channels, fs):
    """Constant REPLACE strip for channels nothing else animates.

    Without it, NLA skips the overlap strip at influence 0 and those channels
    keep their last evaluated value (and Combine would start from RNA defaults).
    """
    if not channels:
        return
    anim = id_obj.animation_data or id_obj.animation_data_create()
    track = anim.nla_tracks.get(TRACK_REST)
    if track is not None and track.strips:
        action, slot = track.strips[0].action, getattr(track.strips[0], "action_slot", None)
    else:
        action, slot = bpy.data.actions.new(f"{id_obj.name}_SuperOverlap_Rest"), None
    values = []
    for path, idx in channels:
        try:
            values.append((path, idx, float(id_obj.path_resolve(path)[idx])))
        except (ValueError, TypeError, IndexError, AttributeError):
            pass

    def fill():
        for path, idx, v in values:
            fc = ensure_fcurve(id_obj, action, path, idx, group_for_path(path))
            write_keys(fc, [fs], [v])

    slot = _with_temp_action(id_obj, action, slot, fill)
    a0 = min(action.frame_range[0], fs)
    _make_strip(anim, TRACK_REST, "Rest", action, slot, a0, "REPLACE", "HOLD")


def has_overlapper_data(obj):
    if BACKUP_KEY in obj or STATIC_KEY in obj:
        return True
    anim = obj.animation_data
    return anim is not None and any(anim.nla_tracks.get(t) is not None
                                    for t in (TRACK_BASE, TRACK_LAYER, TRACK_REST))


# ============================================================================
# Controls / chains
# ============================================================================

def _natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


class Item:
    __slots__ = ("kind", "id_obj", "bone_name")

    def __init__(self, kind, id_obj, bone_name=None):
        self.kind, self.id_obj, self.bone_name = kind, id_obj, bone_name

    @property
    def key(self):
        return (self.id_obj.name, self.bone_name)

    @property
    def name(self):
        return f"{self.id_obj.name}:{self.bone_name}" if self.kind == "BONE" else self.id_obj.name

    @property
    def pose_bone(self):
        return self.id_obj.pose.bones[self.bone_name]

    def target(self):
        return self.pose_bone if self.kind == "BONE" else self.id_obj

    def world(self):
        if self.kind == "BONE":
            return self.id_obj.matrix_world @ self.pose_bone.matrix
        return self.id_obj.matrix_world.copy()

    def basis_matrix(self):
        return self.target().matrix_basis.copy()

    def path(self, prop):
        if self.kind == "BONE":
            return f'pose.bones["{bpy.utils.escape_identifier(self.bone_name)}"].{prop}'
        return prop

    def owns_path(self, path):
        if self.kind == "BONE":
            return path.startswith(f'pose.bones["{bpy.utils.escape_identifier(self.bone_name)}"].')
        return not path.startswith("pose.bones[")

    def ancestor_keys(self):
        if self.kind == "BONE":
            b = self.id_obj.data.bones[self.bone_name].parent
            while b is not None:
                yield (self.id_obj.name, b.name)
                b = b.parent
            obj = self.id_obj
        else:
            obj = self.id_obj
            p = obj.parent
            if p is not None and obj.parent_type == "BONE" and obj.parent_bone in getattr(p.data, "bones", {}):
                b = p.data.bones[obj.parent_bone]
                while b is not None:
                    yield (p.name, b.name)
                    b = b.parent
            obj = p
            if obj is None:
                return
            yield (obj.name, None)
        p = obj.parent
        while p is not None:
            yield (p.name, None)
            p = p.parent


def gather_items(context):
    if context.mode == "POSE" and context.selected_pose_bones:
        return [Item("BONE", pb.id_data, pb.name) for pb in context.selected_pose_bones]
    return [Item("OBJECT", o) for o in context.selected_objects]


def expand_hierarchy(items):
    seen, out = set(), []

    def walk_obj(obj):
        if (obj.name, None) in seen:
            return
        seen.add((obj.name, None))
        out.append(Item("OBJECT", obj))
        for c in sorted(obj.children, key=lambda c: _natural_key(c.name)):
            walk_obj(c)

    def walk_bone(arm, bone):
        if (arm.name, bone.name) in seen:
            return
        seen.add((arm.name, bone.name))
        out.append(Item("BONE", arm, bone.name))
        for c in sorted(bone.children, key=lambda c: _natural_key(c.name)):
            walk_bone(arm, c)

    for it in items:
        if it.kind == "BONE":
            walk_bone(it.id_obj, it.id_obj.data.bones[it.bone_name])
        else:
            walk_obj(it.id_obj)
    return out


class Link:
    """One control in a chain plus all per-frame working data."""

    __slots__ = (
        "item", "idx", "parent", "xform_parent", "children", "depth", "chain_id", "norm",
        "active", "rot_mode", "euler_order",
        "W", "basis_q", "basis_e", "basis_loc", "J",
        "F", "changed", "out_q", "out_loc", "debug_tip",
    )

    def __init__(self, item, idx):
        self.item, self.idx = item, idx
        self.parent = None          # chain predecessor (direction / falloff)
        self.xform_parent = None    # real transform ancestor link (cascade)
        self.children = []
        self.depth = 0
        self.chain_id = 0
        self.norm = 0.0
        self.active = True
        self.W, self.basis_q, self.basis_e, self.basis_loc, self.J = [], [], [], [], []
        self.F = None
        self.changed = False
        self.out_q = self.out_loc = self.debug_tip = None
        mode = item.target().rotation_mode
        self.rot_mode = mode if mode in ("QUATERNION", "AXIS_ANGLE") else "EULER"
        self.euler_order = mode if mode in EULER_ORDERS else "XYZ"


def build_links(items):
    uniq, seen = [], set()
    for it in items:
        if it.key not in seen:
            seen.add(it.key)
            uniq.append(it)
    links = [Link(it, i) for i, it in enumerate(uniq)]
    by_key = {L.item.key: L for L in links}

    for L in links:
        for k in L.item.ancestor_keys():
            if k in by_key:
                L.parent = L.xform_parent = by_key[k]
                break

    if len(links) > 1 and all(L.parent is None for L in links):
        # Flat selection without hierarchy: one chain in natural name order.
        links.sort(key=lambda L: _natural_key(L.item.name))
        for a, b in zip(links, links[1:]):
            b.parent = a

    for L in links:
        if L.parent is not None:
            L.parent.children.append(L)

    def depth_of(L):
        d, p = 0, L.parent
        while p is not None:
            d += 1
            p = p.parent
        return d

    roots = [L for L in links if L.parent is None]
    for cid, root in enumerate(roots):
        stack, members = [root], []
        while stack:
            n = stack.pop()
            n.chain_id = cid
            members.append(n)
            stack.extend(n.children)
        for m in members:
            m.depth = depth_of(m)
        max_d = max(m.depth for m in members)
        for m in members:
            m.norm = m.depth / max_d if max_d > 0 else 0.0
    for L in links:
        L.children.sort(key=lambda c: _natural_key(c.item.name))
    links.sort(key=lambda L: (L.depth, L.chain_id, _natural_key(L.item.name)))
    return links


# ============================================================================
# Sampling
# ============================================================================

def read_basis_quat(target):
    mode = target.rotation_mode
    if mode == "QUATERNION":
        q = target.rotation_quaternion.copy()
        return q.normalized() if q.magnitude > 1e-8 else Quaternion()
    if mode == "AXIS_ANGLE":
        a = target.rotation_axis_angle
        axis = Vector((a[1], a[2], a[3]))
        return Quaternion(axis.normalized(), a[0]) if axis.length > 1e-8 else Quaternion()
    return target.rotation_euler.to_quaternion()


class Track:
    """World-space position/rotation track with fractional, cyclic-aware sampling."""

    __slots__ = ("P", "Q", "fs", "last", "cyclic")

    def __init__(self, P, Q, fs, cyclic):
        self.P, self.Q, self.fs = P, Q, fs
        self.last = len(P) - 1
        self.cyclic = cyclic and self.last > 0

    def at(self, t):
        x = t - self.fs
        if self.cyclic:
            x %= self.last
        elif x <= 0.0:
            return self.P[0], self.Q[0]
        elif x >= self.last:
            return self.P[-1], self.Q[-1]
        i = int(x)
        fr = x - i
        if i >= self.last:
            return self.P[-1], self.Q[-1]
        if fr < 1e-7:
            return self.P[i], self.Q[i]
        return self.P[i].lerp(self.P[i + 1], fr), self.Q[i].slerp(self.Q[i + 1], fr)


# ============================================================================
# Wind
# ============================================================================

def _hash(seg, channel, seed):
    x = math.sin((seg + seed) * 12.9898 + channel * 78.233) * 43758.5453
    return (x - math.floor(x)) * 2.0 - 1.0


def _catmull(p0, p1, p2, p3, t):
    t2 = t * t
    return 0.5 * (2 * p1 + (-p0 + p2) * t + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t2
                  + (-p0 + 3 * p1 - 3 * p2 + p3) * t2 * t)


def _noise(t, step, channel, seed, cycle):
    step = max(step, 1.0)
    if cycle and cycle > 0:
        n_seg = max(2, int(round(cycle / step)))
        u = (t % cycle) / (cycle / n_seg)
        s = int(math.floor(u))
        f = u - s
        h = [_hash((s + o) % n_seg, channel, seed) for o in (-1, 0, 1, 2)]
    else:
        u = t / step
        s = int(math.floor(u))
        f = u - s
        h = [_hash(s + o, channel, seed) for o in (-1, 0, 1, 2)]
    return _catmull(h[0], h[1], h[2], h[3], f)


def wind_noise2(t, speed, seed, cycle):
    """Two-octave smooth noise pair in [-1, 1] (Maya Overlapper key-step = 20/speed)."""
    base = max(20.0 / max(speed, 1e-4), 1.0)
    slow, fast = base * 1.6, base * 0.55
    y = 0.75 * _noise(t, slow, 0, seed, cycle) + 0.25 * _noise(t, fast, 0, seed + 500, cycle)
    z = 0.75 * _noise(t, slow, 1, seed, cycle) + 0.25 * _noise(t, fast, 1, seed + 500, cycle)
    return y, z


def perpendiculars(v):
    v = v.normalized()
    helper = Vector((0, 0, 1)) if abs(v.z) < 0.9 else Vector((1, 0, 0))
    p1 = v.cross(helper).normalized()
    return p1, v.cross(p1).normalized()


# ============================================================================
# Solver
# ============================================================================

def _smoothstep(x):
    x = 0.0 if x < 0.0 else 1.0 if x > 1.0 else x
    return x * x * (3.0 - 2.0 * x)


def _scaled_swing(aim_now, aim, gain, max_angle):
    swing = aim_now.rotation_difference(aim)
    axis, ang = swing.to_axis_angle()
    ang *= gain
    if max_angle > 0.0:
        ang = max(-max_angle, min(max_angle, ang))
    if abs(ang) < 1e-12 or axis.length < 1e-12:
        return Quaternion()
    return Quaternion(axis, ang)


class SolveContext:
    def __init__(self, props, fs, fe, cyclic):
        self.p = props
        self.fs, self.fe = fs, fe
        self.n = fe - fs + 1
        self.cyclic = cyclic
        self.cycle = fe - fs
        self.max_angle = math.radians(props.max_rotation) if props.max_rotation > 0 else 0.0
        wd = Vector(props.wind_direction)
        self.wind_dir = wd.normalized() if wd.length > 1e-8 else Vector((1, 0, 0))

    def weight(self, k):
        if self.cyclic:
            return 1.0
        w = 1.0
        fi, fo = self.p.fade_in, self.p.fade_out
        if fi > 0:
            w *= _smoothstep(k / fi)
        if fo > 0:
            w *= _smoothstep((self.n - 1 - k) / fo)
        return w


def bind_direction(L, links_scale_ref):
    """Whisker direction in the link's own world-rotation frame + natural length."""
    p = links_scale_ref
    W0 = L.W[0]
    Q0 = W0.to_quaternion()
    P0 = W0.translation
    length = None
    world_dir = None

    neighbour = L.children[0] if L.children else None
    if neighbour is not None:
        world_dir = neighbour.W[0].translation - P0
    elif L.parent is not None:
        world_dir = P0 - L.parent.W[0].translation
    dist = world_dir.length if world_dir is not None else 0.0

    if L.item.kind == "BONE":
        bone_len = L.item.id_obj.data.bones[L.item.bone_name].length
        length = (W0.to_3x3() @ Vector((0.0, bone_len, 0.0))).length
    elif dist > 1e-6:
        length = dist

    axis = p.whisker_axis
    if axis != "AUTO":
        ldir = AXIS_VECTORS[axis].copy()
    elif L.item.kind == "BONE":
        ldir = Vector((0.0, 1.0, 0.0))
    elif world_dir is not None and dist > 1e-6:
        ldir = (Q0.inverted() @ world_dir).normalized()
    else:
        ldir = Vector((1.0, 0.0, 0.0))

    base = length if (p.adaptive_scale and length) else 1.0
    return ldir, max(base, 1e-4) / max(p.scale, 1e-4)


def solve_link(L, sc):
    p = sc.p
    n = sc.n

    # --- current world (after ancestors' overlap = cascade) ---------------
    A = L.xform_parent
    while A is not None and not A.changed:
        A = A.xform_parent
    if A is not None and p.cascade:
        C = [A.F[k] @ A.W[k].inverted_safe() for k in range(n)]
    else:
        C = None
    Wc = [C[k] @ L.W[k] for k in range(n)] if C else L.W

    P, Q = [], []
    prev = None
    for M in Wc:
        q = M.to_quaternion()
        if prev is not None:
            q.make_compatible(prev)
        prev = q
        P.append(M.translation.copy())
        Q.append(q)
    track = Track(P, Q, sc.fs, sc.cyclic)

    if not L.active:
        L.F = Wc
        L.changed = C is not None
        return

    # --- per-link parameters ---------------------------------------------
    t = L.norm
    delay = max(p.softness, 0.0) * (1.0 + p.delay_falloff * t)
    delay *= 1.0 + (p.tip_delay_multiplier - 1.0) * (t ** max(p.tip_falloff_power, 0.01))
    delay = max(delay, 0.0)
    if p.root_strength == p.tip_strength:
        strength = p.root_strength
    else:
        strength = p.root_strength + (p.tip_strength - p.root_strength) * (t ** max(p.falloff_power, 0.01))
    strength *= p.amount

    ldir, wl = bind_direction(L, p)
    perp1, perp2 = perpendiculars(ldir)
    gravity = Vector((0.0, 0.0, -p.gravity * wl)) if p.gravity > 0 else None
    wind_amp = 0.35 * wl * p.wind_scale if p.use_wind else 0.0
    wind_seed = p.wind_seed + L.chain_id * 131
    wind_cycle = sc.cycle if sc.cyclic else 0
    wind_t_off = L.depth * p.wind_travel

    def target_at(tt):
        Pt, Qt = track.at(tt)
        tip = Pt + (Qt @ ldir) * wl
        if gravity is not None:
            tip += gravity
        if wind_amp > 0.0:
            wy, wz = wind_noise2(tt - sc.fs - wind_t_off, p.wind_speed, wind_seed, wind_cycle)
            if p.wind_mode == "DIRECTIONAL":
                gust = 0.6 + 0.4 * (0.5 + 0.5 * wy)
                flutter = ((Qt @ perp1) * wz + (Qt @ perp2) * wy) * 0.3
                tip += (sc.wind_dir * gust + flutter) * wind_amp
            else:
                tip += ((Qt @ perp1) * wy + (Qt @ perp2) * wz) * wind_amp
        return Pt, tip

    # --- aim per frame -------------------------------------------------------
    aims = [None] * n
    tips = [None] * n
    if p.solver == "SPRING":
        # Detune toward the tip: identical frequencies make each child resonate
        # with its parent (amplitude grows ~1/(2*damping) per link).
        omega = (1.0 + p.tip_stiffness * t) / max(delay, 0.3)
        zeta = p.damping
        sub = max(1, p.substeps)
        dt = 1.0 / sub
        w2, c = omega * omega, 2.0 * zeta * omega
        pivot0, tip0 = target_at(sc.fs)
        pos = tip0.copy()
        vel = Vector((0.0, 0.0, 0.0))
        prev_pivot = pivot0
        if sc.cyclic and sc.cycle > 0:
            steps = sc.cycle * (p.preroll_cycles + 1)
            record_from = sc.cycle * p.preroll_cycles
        else:
            steps = n - 1
            record_from = 0
            aims[0] = tip0 - P[0]
            tips[0] = tip0.copy()
        for step in range(steps):
            base_t = sc.fs + step
            for s in range(sub):
                tt = base_t + (s + 1) * dt
                pivot, T = target_at(tt)
                pvel = (pivot - prev_pivot) / dt
                prev_pivot = pivot
                vel += (w2 * (T - pos) - c * vel) * dt
                pos += vel * dt
                r = pos - pivot
                rl = r.length
                if rl > 1e-9:
                    nh = r / rl
                    pos = pivot + nh * wl
                    vel -= nh * (vel - pvel).dot(nh)
            if step + 1 > record_from:
                k = (step + 1) % sc.cycle if sc.cyclic else step + 1
                aims[k] = pos - P[k]
                tips[k] = pos.copy()
        if sc.cyclic:
            aims[n - 1] = aims[0]
            tips[n - 1] = tips[0]
    else:
        for k in range(n):
            _, target = target_at(sc.fs + k - delay)
            aims[k] = target - P[k]
            tips[k] = target

    # --- swing / translate / outputs -----------------------------------------
    max_t = p.max_translation
    out_q, out_loc, F = [], ([] if p.add_translate else None), []
    for k in range(n):
        w = sc.weight(k)
        aim_now = Q[k] @ ldir
        aim = aims[k]
        if aim.length < 1e-6:
            swing = Quaternion()
        else:
            swing = _scaled_swing(aim_now, aim.normalized(), strength * w, sc.max_angle)

        d_world = None
        if p.add_translate:
            Pd, _ = track.at(sc.fs + k - delay)
            d_world = (Pd - P[k]) * (p.translate_strength * strength * w)
            if max_t > 0 and d_world.length > max_t:
                d_world *= max_t / d_world.length

        M = Matrix.Translation(P[k]) @ swing.to_matrix().to_4x4() @ Matrix.Translation(-P[k]) @ Wc[k]
        if d_world is not None:
            M.translation += d_world
        F.append(M)

        delta_local = Q[k].inverted() @ swing @ Q[k]
        q = L.basis_q[k] @ delta_local
        q.normalize()
        out_q.append(q)
        if out_loc is not None:
            J = L.J[k] if C is None else C[k].to_3x3() @ L.J[k]
            out_loc.append(L.basis_loc[k] + J.inverted_safe() @ d_world)

    L.F, L.changed = F, True
    L.out_q, L.out_loc = out_q, out_loc
    L.debug_tip = tips


# ============================================================================
# Output channels
# ============================================================================

def rotation_channels(L, combine):
    """Return (prop, [[v_frame0, v_frame1...] per channel])."""
    n = len(L.out_q)
    target_path = {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle",
                   "EULER": "rotation_euler"}[L.rot_mode]
    path = L.item.path(target_path)
    if L.rot_mode == "QUATERNION":
        animated = combine and any(is_channel_animated(L.item.id_obj, path, c) for c in range(4))
        vals, prev = [], None
        for k in range(n):
            q = L.out_q[k]
            if combine:
                lower = L.basis_q[k] if animated else Quaternion()
                q = lower.inverted() @ q
            q = q.copy()
            if prev is not None:
                q.make_compatible(prev)
            prev = q
            vals.append(tuple(q))
        return target_path, [list(ch) for ch in zip(*vals)]

    if L.rot_mode == "AXIS_ANGLE":  # always written as full values (REPLACE layer)
        vals, prev_axis = [], None
        for q in L.out_q:
            axis, ang = q.to_axis_angle()
            if axis.length < 1e-8:
                axis = Vector((0.0, 1.0, 0.0))
            if prev_axis is not None and axis.dot(prev_axis) < 0.0:
                axis, ang = -axis, -ang
            prev_axis = axis
            vals.append((ang, axis.x, axis.y, axis.z))
        return target_path, [list(ch) for ch in zip(*vals)]

    order = L.euler_order
    animated = [combine and is_channel_animated(L.item.id_obj, path, c) for c in range(3)]
    vals, prev = [], None
    for k in range(n):
        compat = prev if prev is not None else L.basis_e[k]
        e = L.out_q[k].to_euler(order, compat)
        prev = e
        if combine:
            vals.append(tuple(e[c] - (L.basis_e[k][c] if animated[c] else 0.0) for c in range(3)))
        else:
            vals.append(tuple(e))
    return target_path, [list(ch) for ch in zip(*vals)]


def location_channels(L, combine):
    if L.out_loc is None:
        return None
    path = L.item.path("location")
    animated = [combine and is_channel_animated(L.item.id_obj, path, c) for c in range(3)]
    chans = []
    for c in range(3):
        if combine:
            chans.append([L.out_loc[k][c] - (L.basis_loc[k][c] if animated[c] else 0.0)
                          for k in range(len(L.out_loc))])
        else:
            chans.append([v[c] for v in L.out_loc])
    return "location", chans


def channel_list(L, add_translate):
    prop = {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle",
            "EULER": "rotation_euler"}[L.rot_mode]
    n = 3 if L.rot_mode == "EULER" else 4
    out = [(L.item.path(prop), c) for c in range(n)]
    if add_translate:
        out += [(L.item.path("location"), c) for c in range(3)]
    return out


def collect_channels(L, combine):
    out = []
    prop, chans = rotation_channels(L, combine)
    out.append((L.item.path(prop), chans))
    loc = location_channels(L, combine)
    if loc is not None:
        out.append((L.item.path(loc[0]), loc[1]))
    return out


# ============================================================================
# Debug helpers
# ============================================================================

def get_or_create_collection(name, scene):
    coll = bpy.data.collections.get(name)
    if coll is None:
        coll = bpy.data.collections.new(name)
    if coll.name not in scene.collection.children:
        scene.collection.children.link(coll)
    return coll


def remove_debug(scene=None):
    coll = bpy.data.collections.get(DEBUG_COLL)
    if coll is not None:
        for obj in list(coll.objects):
            act = obj.animation_data.action if obj.animation_data else None
            bpy.data.objects.remove(obj, do_unlink=True)
            if act is not None and act.users == 0:
                bpy.data.actions.remove(act)
        bpy.data.collections.remove(coll)
    for obj in list(bpy.data.objects):
        if obj.name.startswith(DEBUG_PREFIX):
            bpy.data.objects.remove(obj, do_unlink=True)


def build_debug(scene, links, frames):
    remove_debug()
    coll = get_or_create_collection(DEBUG_COLL, scene)
    for L in links:
        if not L.active or L.debug_tip is None:
            continue
        e = bpy.data.objects.new(f"{DEBUG_PREFIX}{L.item.name}", None)
        e.empty_display_type = "SPHERE"
        e.empty_display_size = 0.05
        coll.objects.link(e)
        act = ensure_action(e, f"{e.name}_Action")
        for c in range(3):
            fc = ensure_fcurve(e, act, "location", c, "Target")
            write_keys(fc, frames, [v[c] for v in L.debug_tip])


def add_to_selection_set(links):
    objs = [L.item.id_obj for L in links if L.active and L.item.kind == "OBJECT"]
    if objs:
        coll = bpy.data.collections.get(SET_NAME) or bpy.data.collections.new(SET_NAME)
        if coll.name not in bpy.context.scene.collection.children:
            bpy.context.scene.collection.children.link(coll)
        for o in objs:
            if o.name not in coll.objects:
                coll.objects.link(o)
    for L in links:
        if not L.active or L.item.kind != "BONE":
            continue
        arm = L.item.id_obj.data
        try:
            bc = arm.collections.get(SET_NAME) or arm.collections.new(SET_NAME)
            bc.assign(arm.bones[L.item.bone_name])
        except AttributeError:
            pass


# ============================================================================
# Main
# ============================================================================

def get_frame_range(scene):
    if scene.use_preview_range:
        return scene.frame_preview_start, scene.frame_preview_end
    return scene.frame_start, scene.frame_end


def run_overlapper(context, props):
    scene = context.scene
    items = gather_items(context)
    if props.hierarchy_mode:
        items = expand_hierarchy(items)
    if not items:
        return False, "Select controls (objects, or pose bones in Pose Mode)."

    links = build_links(items)
    if props.dont_use_first:
        for L in links:
            if L.depth == 0:
                L.active = False
    active = [L for L in links if L.active]
    if not active:
        return False, "Nothing to overlap after 'Skip chain roots'."

    fs, fe = (int(v) for v in get_frame_range(scene))
    if fe <= fs:
        return False, "Invalid frame range."
    cyclic = props.cycle_mode
    use_layer = props.bake_mode == "LAYER"

    ids = {}
    for L in active:
        ids.setdefault(L.item.id_obj.name, (L.item.id_obj, []))[1].append(L)

    # --- validation ------------------------------------------------------
    for id_obj, _ in ids.values():
        anim = id_obj.animation_data
        if anim is None:
            continue
        if getattr(anim, "use_tweak_mode", False):
            return False, f"Exit NLA tweak mode on '{id_obj.name}' first."
        if use_layer:
            if not anim.use_nla:
                return False, f"Enable NLA evaluation on '{id_obj.name}' to bake a layer."
            if any(t.is_solo for t in anim.nla_tracks):
                return False, f"Disable NLA solo tracks on '{id_obj.name}' first."

    # --- clear previous results for exactly these controls ----------------
    for id_obj, group in ids.values():
        owned = [L.item for L in group]

        def pred(path, owned=owned):
            return any(it.owns_path(path) for it in owned)

        restore_direct(id_obj, pred)
        need_replace = any(L.rot_mode == "AXIS_ANGLE" for L in group)
        strip = layer_strip(id_obj)
        if strip is not None and use_layer and (strip.blend_type == "REPLACE") != need_replace:
            restore_layer(id_obj)  # blend-type change: rebuild layer from scratch
        else:
            restore_layer(id_obj, pred)

    original = (scene.frame_current, scene.frame_subframe)
    frames = list(range(fs, fe + 1))
    n = len(frames)
    wm = context.window_manager

    # --- 1. sample (single pass) -----------------------------------------
    try:
        wm.progress_begin(0, n * 2)
    except Exception:
        pass
    try:
        for k, f in enumerate(frames):
            scene.frame_set(f)
            for L in links:
                W = L.item.world()
                L.W.append(W)
                if not L.active:
                    continue
                tgt = L.item.target()
                L.basis_q.append(read_basis_quat(tgt))
                if L.rot_mode == "EULER":
                    e = tgt.rotation_euler.copy()
                    L.basis_e.append(e)
                if props.add_translate:
                    L.basis_loc.append(tgt.location.copy())
                    L.J.append((W @ L.item.basis_matrix().inverted_safe()).to_3x3())
            try:
                wm.progress_update(k)
            except Exception:
                pass
        for L in active:
            prev = None
            for q in L.basis_q:
                if prev is not None:
                    q.make_compatible(prev)
                prev = q

        # --- 2. solve root -> tip ------------------------------------------
        sc = SolveContext(props, fs, fe, cyclic)
        for i, L in enumerate(links):
            solve_link(L, sc)
            try:
                wm.progress_update(n + int(n * (i + 1) / len(links)))
            except Exception:
                pass

        # --- 3. write --------------------------------------------------------
        tol = props.redundant_tolerance if props.delete_redundant else 0.0
        for id_obj, group in ids.values():
            if use_layer:
                write_layer(id_obj, group, frames, tol, fs, fe, props)
            else:
                write_direct(id_obj, group, frames, tol)

        if props.create_selection_set:
            add_to_selection_set(links)
        if props.debug_mode:
            build_debug(scene, links, frames)
        else:
            remove_debug()
    finally:
        try:
            wm.progress_end()
        except Exception:
            pass
        scene.frame_set(original[0], subframe=original[1])

    mode = "layer" if use_layer else "keys"
    return True, f"Overlap baked to {mode} on {len(active)} control(s), {n} frames."


def write_direct(id_obj, group, frames, tol):
    store = backup_load(id_obj)
    pending = []
    for L in group:
        for path, chans in collect_channels(L, combine=False):
            for c, values in enumerate(chans):
                pending.append((path, c, values))
    cb = active_channelbag(id_obj)
    for path, c, _ in pending:
        key = _chan_key(path, c)
        if key not in store:
            fc = find_fcurve(cb, path, c)
            store[key] = snapshot_fcurve(fc) if fc is not None else None
    record_statics(id_obj, [(path, c) for path, c, _ in pending])
    anim = id_obj.animation_data
    if (anim is None or anim.action is None) and CREATED_KEY not in id_obj:
        action = ensure_action(id_obj)
        id_obj[CREATED_KEY] = action.name
    else:
        action = ensure_action(id_obj)
    for path, c, values in pending:
        fc = ensure_fcurve(id_obj, action, path, c, group_for_path(path))
        fr, vals = decimate(frames, values, tol)
        write_range(fc, fr, vals, keep_outside=True)
    backup_save(id_obj, store)


def write_layer(id_obj, group, frames, tol, fs, fe, props):
    anim = id_obj.animation_data or id_obj.animation_data_create()
    replace = any(L.rot_mode == "AXIS_ANGLE" for L in group)
    existing = layer_strip(id_obj)
    if existing is not None:
        replace = replace or existing.blend_type == "REPLACE"

    channels = [ch for L in group for ch in channel_list(L, L.out_loc is not None)]
    record_statics(id_obj, channels)
    add_rest_channels(id_obj, [ch for ch in channels if not is_channel_animated(id_obj, *ch)], fs)

    # Every written channel now has a lower value in the NLA stack -> pure deltas.
    pending = []
    for L in group:
        for path, chans in collect_channels(L, combine=not replace):
            for c, values in enumerate(chans):
                pending.append((path, c, values))

    if anim.nla_tracks.get(TRACK_BASE) is None:
        push_base_to_nla(id_obj, fs, fe)

    if existing is not None:
        layer_action, slot = existing.action, getattr(existing, "action_slot", None)
        influence = existing.influence
    else:
        layer_action = bpy.data.actions.new(f"{id_obj.name}_SuperOverlap")
        slot, influence = None, 1.0

    def fill():
        for path, c, values in pending:
            fc = ensure_fcurve(id_obj, layer_action, path, c, group_for_path(path))
            fr, vals = decimate(frames, values, tol)
            write_range(fc, fr, vals, keep_outside=False)

    slot = _with_temp_action(id_obj, layer_action, slot, fill)
    _make_strip(anim, TRACK_LAYER, "Overlap", layer_action, slot,
                math.floor(layer_action.frame_range[0]),
                "REPLACE" if replace else "COMBINE", "NOTHING", influence, live=True)


# ============================================================================
# Properties
# ============================================================================

def _fp(name, desc, default, mn=0.0, mx=None, smx=None, **kw):
    args = dict(name=name, description=desc, default=default, min=mn)
    if mx is not None:
        args["max"] = mx
    if smx is not None:
        args["soft_max"] = smx
    args.update(kw)
    return bpy.props.FloatProperty(**args)


class SuperOverlapperProperties(bpy.types.PropertyGroup):
    solver: bpy.props.EnumProperty(
        name="Solver",
        items=(
            ("DELAY", "Delay", "Classic Maya-style time-offset aim. Predictable, no overshoot"),
            ("SPRING", "Spring", "Damped spring dynamics. Overshoot, settle, jiggle"),
        ),
        default="DELAY",
    )
    softness: _fp("Softness", "Lag in frames. Spring: same lag at Damping 0.5, lower damping adds bounce",
                  3.0, 0.0, 120.0, 30.0)
    scale: _fp("Scale", "Overlap amplitude. Higher = shorter whisker = bigger swings from translation",
               1.0, 0.0001, 50.0, 10.0)
    amount: _fp("Amount", "Global multiplier on overlap rotation/translation", 1.0, 0.0, 10.0, 2.0)
    damping: _fp("Damping", "Spring damping ratio. 1 = no overshoot, 0.1 = very bouncy", 0.5, 0.01, 2.0)
    substeps: bpy.props.IntProperty(name="Substeps", description="Spring integration steps per frame",
                                    default=4, min=1, max=32)
    tip_stiffness: _fp("Tip Stiffness",
                       "Spring: extra stiffness toward the tip. Detunes links so they don't resonate; "
                       "0 = uniform (can whip violently at low damping)", 1.0, 0.0, 10.0, 4.0)
    preroll_cycles: bpy.props.IntProperty(
        name="Pre-roll Cycles", description="Cycle mode: loops simulated before recording, so the loop is seamless",
        default=3, min=1, max=10)
    gravity: _fp("Gravity", "Constant downward pull on each whisker (fraction of its length)", 0.0, 0.0, 5.0, 1.0)
    cascade: bpy.props.BoolProperty(
        name="Cascade", default=True,
        description="Each link reacts to its parent's overlapped motion (Maya-faithful). "
                    "Off = legacy per-link behaviour (overlap stacks up the chain)")

    root_strength: _fp("Root Strength", "Overlap strength at the root side of the chain", 1.0, 0.0, None, 3.0)
    tip_strength: _fp("Tip Strength", "Overlap strength at the tip", 1.0, 0.0, None, 5.0)
    falloff_power: _fp("Falloff Power", "Shape of root-to-tip strength interpolation", 1.0, 0.01, None, 5.0)
    delay_falloff: _fp("Delay Falloff", "Extra delay toward the tip (0 = same delay everywhere)", 0.0, 0.0, 5.0)
    tip_delay_multiplier: _fp("Tip Delay", "Delay multiplier at the tip (1 = unchanged)", 1.0, 0.0, None, 5.0)
    tip_falloff_power: _fp("Tip Falloff", "How quickly the tip delay ramps up", 1.0, 0.01, None, 5.0)
    whisker_axis: bpy.props.EnumProperty(
        name="Aim Axis",
        description="Local axis that trails behind. Auto: bones use Y, objects aim at their child",
        items=(("AUTO", "Auto", ""), ("X", "X", ""), ("Y", "Y", ""), ("Z", "Z", ""),
               ("NEG_X", "-X", ""), ("NEG_Y", "-Y", ""), ("NEG_Z", "-Z", "")),
        default="AUTO",
    )

    add_translate: bpy.props.BoolProperty(name="Translate", description="Also overlap translation", default=False)
    translate_strength: _fp("Translate Strength", "Delayed positional motion added to location", 1.0, 0.0, None, 5.0)
    max_rotation: _fp("Max Angle", "Clamp on the overlap angle added per link, degrees (0 = off)",
                      0.0, 0.0, 180.0)
    max_translation: _fp("Max Distance", "Clamp on overlap translation distance (0 = off)", 0.0, 0.0, None, 10.0)
    fade_in: _fp("Fade In", "Frames to ramp overlap in at range start (ignored in Cycle)", 0.0, 0.0, None, 48.0)
    fade_out: _fp("Fade Out", "Frames to ramp overlap out at range end (ignored in Cycle)", 0.0, 0.0, None, 48.0)

    use_wind: bpy.props.BoolProperty(name="Wind", description="Procedural wind", default=False)
    wind_mode: bpy.props.EnumProperty(
        name="Wind Mode",
        items=(("TURBULENCE", "Turbulence", "Random sway around the pose (original behaviour)"),
               ("DIRECTIONAL", "Directional", "Gusting push along a world direction, plus flutter")),
        default="TURBULENCE",
    )
    wind_scale: _fp("Strength", "Wind amplitude relative to whisker length", 1.0, 0.0, 50.0, 10.0)
    wind_speed: _fp("Speed", "Wind frequency (key step = 20 / speed frames)", 1.0, 0.0001, 50.0, 10.0)
    wind_travel: _fp("Travel", "Frames the wind lags per link down the chain (wave)", 1.0, 0.0, None, 10.0)
    wind_seed: bpy.props.IntProperty(name="Seed", default=0, min=0)
    wind_direction: bpy.props.FloatVectorProperty(name="Direction", size=3, default=(1.0, 0.0, 0.0),
                                                  subtype="DIRECTION")

    dont_use_first: bpy.props.BoolProperty(name="Skip chain roots",
                                           description="Don't overlap the root of each chain", default=False)
    hierarchy_mode: bpy.props.BoolProperty(name="Include children",
                                           description="Add all child objects / bones", default=False)
    cycle_mode: bpy.props.BoolProperty(
        name="Cycle", default=False,
        description="Loopable result. Assumes the last frame of the range equals the first")
    bake_mode: bpy.props.EnumProperty(
        name="Output",
        items=(("LAYER", "NLA Layer", "Additive Combine layer over the untouched source. "
                                      "Strip influence = overlap amount, live"),
               ("KEYS", "Bake Keys", "Write into the active action (restorable)")),
        default="LAYER",
    )
    adaptive_scale: bpy.props.BoolProperty(name="Adaptive scale", default=True,
                                           description="Whisker length from bone length / link spacing")
    create_selection_set: bpy.props.BoolProperty(name="Selection set", default=False,
                                                 description="Add overlapped controls to SuperOverlapperSet")
    delete_redundant: bpy.props.BoolProperty(name="Reduce keys", default=False,
                                             description="Remove keys reproducible within tolerance")
    redundant_tolerance: _fp("Tolerance", "Max error allowed by Reduce keys", 0.0005, 0.0, None, 0.05,
                             precision=5)
    debug_mode: bpy.props.BoolProperty(name="Debug targets", default=False,
                                       description="Keep keyed empties showing each whisker target")
    show_chain: bpy.props.BoolProperty(default=False)
    show_wind: bpy.props.BoolProperty(default=False)
    show_limits: bpy.props.BoolProperty(default=False)
    show_options: bpy.props.BoolProperty(default=True)


PRESETS = {
    "TAIL": dict(solver="SPRING", softness=3.0, damping=0.45, scale=1.0, root_strength=0.6, tip_strength=1.2,
                 delay_falloff=0.5, gravity=0.0, dont_use_first=False),
    "HAIR": dict(solver="SPRING", softness=2.0, damping=0.35, scale=1.5, root_strength=0.4, tip_strength=1.0,
                 delay_falloff=1.0, gravity=0.15),
    "ANTENNA": dict(solver="SPRING", softness=1.5, damping=0.15, scale=1.0, root_strength=1.0, tip_strength=1.0,
                    delay_falloff=0.0, gravity=0.0),
    "CAPE": dict(solver="DELAY", softness=4.0, scale=0.8, root_strength=0.5, tip_strength=1.0,
                 delay_falloff=1.0, gravity=0.2, use_wind=True, wind_mode="DIRECTIONAL", wind_scale=0.6),
    "CLASSIC": dict(solver="DELAY", softness=3.0, scale=1.0, root_strength=1.0, tip_strength=1.0,
                    delay_falloff=0.0, gravity=0.0, use_wind=False),
}


# ============================================================================
# Operators
# ============================================================================

def _has_selection(context):
    if context.mode == "POSE":
        return bool(context.selected_pose_bones)
    return bool(context.selected_objects)


class SOVL_OT_run(bpy.types.Operator):
    bl_idname = "super_overlapper.run"
    bl_label = "Overlap"
    bl_description = "Bake overlapping / follow-through animation on the selected chains"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _has_selection(context)

    def execute(self, context):
        import time
        t0 = time.perf_counter()
        try:
            ok, msg = run_overlapper(context, context.scene.super_overlapper)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            self.report({"ERROR"}, f"Super Overlapper failed: {type(exc).__name__}: {exc}")
            return {"CANCELLED"}
        if not ok:
            self.report({"WARNING"}, msg)
            return {"CANCELLED"}
        self.report({"INFO"}, f"{msg} ({time.perf_counter() - t0:.2f}s)")
        return {"FINISHED"}


class SOVL_OT_restore(bpy.types.Operator):
    bl_idname = "super_overlapper.restore"
    bl_label = "Restore"
    bl_description = "Remove overlap and restore the original animation"
    bl_options = {"REGISTER", "UNDO"}

    scope: bpy.props.EnumProperty(
        items=(("SELECTED", "Selected", "Selected controls only"), ("ALL", "All", "Every object in the file")),
        default="SELECTED",
    )

    @classmethod
    def poll(cls, context):
        return any(has_overlapper_data(o) for o in bpy.data.objects)

    def execute(self, context):
        count = 0
        if self.scope == "ALL":
            for obj in bpy.data.objects:
                hit = restore_direct(obj) > 0
                hit = restore_layer(obj) or hit
                count += int(hit)
        else:
            items = gather_items(context)
            if context.scene.super_overlapper.hierarchy_mode:
                items = expand_hierarchy(items)
            by_id = {}
            for it in items:
                by_id.setdefault(it.id_obj.name, (it.id_obj, []))[1].append(it)
            for id_obj, its in by_id.values():
                def pred(path, its=its):
                    return any(i.owns_path(path) for i in its)
                hit = restore_direct(id_obj, pred) > 0
                hit = restore_layer(id_obj, pred) or hit
                count += int(hit)
        context.scene.frame_set(context.scene.frame_current)
        if count == 0:
            self.report({"WARNING"}, "Nothing to restore.")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Restored original animation on {count} object(s).")
        return {"FINISHED"}


class SOVL_OT_reset(bpy.types.Operator):
    bl_idname = "super_overlapper.reset"
    bl_label = "Reset Settings"
    bl_description = "Reset all Super Overlapper settings to defaults"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        props = context.scene.super_overlapper
        for prop in props.bl_rna.properties:
            if prop.identifier in ("rna_type", "name") or prop.is_readonly:
                continue
            props.property_unset(prop.identifier)
        return {"FINISHED"}


class SOVL_OT_preset(bpy.types.Operator):
    bl_idname = "super_overlapper.preset"
    bl_label = "Apply Preset"
    bl_description = "Load a starting point for common setups"
    bl_options = {"REGISTER", "UNDO"}

    preset: bpy.props.EnumProperty(items=(
        ("CLASSIC", "Classic", "Original Overlapper feel"),
        ("TAIL", "Tail", "Springy tail"),
        ("HAIR", "Hair / Ponytail", "Soft, bouncy, slight droop"),
        ("ANTENNA", "Antenna", "Stiff with lots of jiggle"),
        ("CAPE", "Cape / Flag", "Slow follow + directional wind"),
    ))

    def execute(self, context):
        props = context.scene.super_overlapper
        for k, v in PRESETS[self.preset].items():
            setattr(props, k, v)
        return {"FINISHED"}


class SOVL_OT_cleanup(bpy.types.Operator):
    bl_idname = "super_overlapper.cleanup"
    bl_label = "Clean Debug"
    bl_description = "Delete Super Overlapper debug helpers"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        remove_debug()
        return {"FINISHED"}


# ============================================================================
# UI
# ============================================================================

def _foldout(layout, props, flag, text, icon):
    box = layout.box()
    row = box.row(align=True)
    row.prop(props, flag, text=text, icon="TRIA_DOWN" if getattr(props, flag) else "TRIA_RIGHT", emboss=False)
    row.label(text="", icon=icon)
    return box if getattr(props, flag) else None


class SOVL_PT_panel(bpy.types.Panel):
    bl_label = "Super Overlapper"
    bl_idname = "SOVL_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Overlapper"

    def draw_header(self, context):
        self.layout.label(text="", icon="ONIONSKIN_ON")

    def draw(self, context):
        layout = self.layout
        p = context.scene.super_overlapper
        has_sel = _has_selection(context)
        if not has_sel:
            layout.label(text="Select controls or pose bones.", icon="INFO")

        row = layout.row(align=True)
        row.prop(p, "solver", expand=True)
        row.operator_menu_enum("super_overlapper.preset", "preset", text="", icon="PRESET")

        col = layout.column(align=True)
        col.prop(p, "softness", icon="MOD_SOFT")
        col.prop(p, "scale", icon="FULLSCREEN_ENTER")
        col.prop(p, "amount")
        if p.solver == "SPRING":
            col.separator()
            col.prop(p, "damping")
            col.prop(p, "tip_stiffness")
            col.prop(p, "substeps")
            if p.cycle_mode:
                col.prop(p, "preroll_cycles")
        col.prop(p, "gravity")

        row = layout.row(align=True)
        row.prop(p, "cascade", toggle=True, icon="LINKED")
        row.prop(p, "cycle_mode", toggle=True, icon="FILE_REFRESH")

        box = _foldout(layout, p, "show_chain", "Chain Falloff", "OUTLINER_DATA_ARMATURE")
        if box:
            c = box.column(align=True)
            c.prop(p, "root_strength")
            c.prop(p, "tip_strength")
            c.prop(p, "falloff_power")
            c.separator()
            c.prop(p, "delay_falloff")
            c.prop(p, "tip_delay_multiplier")
            c.prop(p, "tip_falloff_power")
            box.prop(p, "whisker_axis")

        box = layout.box()
        box.prop(p, "use_wind", icon="FORCE_WIND", toggle=True)
        if p.use_wind:
            box.row().prop(p, "wind_mode", expand=True)
            c = box.column(align=True)
            c.prop(p, "wind_scale")
            c.prop(p, "wind_speed")
            c.prop(p, "wind_travel")
            c.prop(p, "wind_seed")
            if p.wind_mode == "DIRECTIONAL":
                box.prop(p, "wind_direction", text="")

        box = _foldout(layout, p, "show_limits", "Translate, Limits & Fades", "CON_ROTLIMIT")
        if box:
            box.prop(p, "add_translate")
            if p.add_translate:
                box.prop(p, "translate_strength")
                box.prop(p, "max_translation")
            box.prop(p, "max_rotation")
            c = box.column(align=True)
            c.enabled = not p.cycle_mode
            c.prop(p, "fade_in")
            c.prop(p, "fade_out")

        box = _foldout(layout, p, "show_options", "Output & Options", "PREFERENCES")
        if box:
            box.row().prop(p, "bake_mode", expand=True)
            c = box.column()
            c.prop(p, "dont_use_first")
            c.prop(p, "hierarchy_mode")
            c.prop(p, "adaptive_scale")
            row = c.row(align=True)
            row.prop(p, "delete_redundant")
            sub = row.row()
            sub.enabled = p.delete_redundant
            sub.prop(p, "redundant_tolerance", text="")
            c.prop(p, "create_selection_set")
            c.prop(p, "debug_mode")

        obj = context.object
        strip = layer_strip(obj) if obj is not None else None
        if strip is not None:
            lb = layout.box()
            lb.label(text=f"Layer on {obj.name} ({strip.blend_type.title()})", icon="NLA")
            lb.prop(strip, "influence", text="Overlap Amount (live)", slider=True)
            lb.prop(strip, "mute", text="Mute Layer")

        layout.separator()
        row = layout.row(align=True)
        row.enabled = has_sel
        row.scale_y = 1.6
        row.operator("super_overlapper.run", icon="MOD_WAVE")

        row = layout.row(align=True)
        row.operator("super_overlapper.restore", text="Restore", icon="RECOVER_LAST").scope = "SELECTED"
        row.operator("super_overlapper.restore", text="Restore All", icon="LOOP_BACK").scope = "ALL"
        row = layout.row(align=True)
        row.operator("super_overlapper.reset", icon="FILE_REFRESH")
        row.operator("super_overlapper.cleanup", icon="TRASH")


# ============================================================================
# Registration
# ============================================================================

classes = (
    SuperOverlapperProperties,
    SOVL_OT_run,
    SOVL_OT_restore,
    SOVL_OT_reset,
    SOVL_OT_preset,
    SOVL_OT_cleanup,
    SOVL_PT_panel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.super_overlapper = bpy.props.PointerProperty(type=SuperOverlapperProperties)


def unregister():
    if hasattr(bpy.types.Scene, "super_overlapper"):
        del bpy.types.Scene.super_overlapper
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
