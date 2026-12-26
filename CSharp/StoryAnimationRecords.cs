using System.Text;
using static MoenotesAssets.Config;
using static MoenotesAssets.UnityTree;

namespace MoenotesAssets;

/// <summary>Project normalized worker JSON into the two distinct player records. The original
/// fields retain their PPtrs for resource validation; only the flattened Animator uses AnimRecords.</summary>
internal static class StoryAnimationRecords
{
    internal static void Project(PyObject document) => Project(document, ui: true);

    internal static void Project(PyObject document, bool ui)
    {
        var nodes = List(document.Get("nodes")).Select(Obj).ToArray();
        var controllers = new PyObject(); var clips = new PyObject(); var full = new PyObject();
        var changes = new List<(PyObject Component, PyObject Controller, PyObject? Ui)>();
        foreach (var node in nodes)
        {
            var animators = List(node.Get("components")).Select(Obj)
                .Where(c => c.Get("type") is "Animator" or "UnityEngine.Animator").ToArray();
            if (animators.Length == 0) continue;
            var path = Name(node.Get("path"), "Animator node path");
            Require(animators.Length == 1, $"{path}: duplicate Animator");
            var component = animators[0]; var fields = Obj(component.Get("fields"));
            if (!ui && fields.ContainsKey("m_Controller") && fields["m_Controller"] == null) continue;
            var (name, tree) = Reference(fields.Get("m_Controller"), "AnimatorController", "controller", path);
            var enabled = Flag(fields, "m_Enabled"); var keep = Flag(fields, "m_KeepAnimatorStateOnDisable");
            var mode = Long(fields.Get("m_UpdateMode"));
            Require(mode == 0 && (!ui || (enabled && !keep)) && !Flag(fields, "m_ApplyRootMotion", false) &&
                (ui || Long(fields.Get("m_CullingMode")) == 0), $"{path}: unsupported Animator settings");
            var controller = Controller(tree, name, nodes, path, ui);
            Add(full, name, controller, "controller");
            PyObject? animator = null;
            if (ui)
            {
                Add(controllers, name, UiController(controller), "UI controller");
                foreach (var clip in List(controller["clips"]).Select(Obj))
                    Add(clips, $"{name}/{clip["clip"]}", UiClip(clip), "UI clip");
                animator = new PyObject { ["controller"] = name, ["enabled"] = enabled, ["updateMode"] = mode, ["keepStateOnDisable"] = keep };
                if (component.TryGetValue("uiAnimator", out var existing))
                    Require(PyJson.Dumps(existing) == PyJson.Dumps(animator), $"{path}: conflicting uiAnimator");
            }
            changes.Add((component, controller, animator));
        }
        if (changes.Count == 0) return;
        if (ui)
        {
            // Check both tables before publishing any of the changes.
            foreach (var (key, table) in new[] { ("controllers", controllers), ("clips", clips) })
                if (document.TryGetValue(key, out var existing))
                    foreach (var (id, value) in Obj(existing)) Add(table, id, Obj(value), key);
            document["controllers"] = controllers; document["clips"] = clips;
        }
        foreach (var (component, controller, animator) in changes)
        {
            component["m_Controller"] = controller;
            if (animator != null) component["uiAnimator"] = animator;
        }
    }

    static void Add(PyObject table, string key, PyObject record, string kind)
    {
        if (table.TryGetValue(key, out var previous))
            Require(PyJson.Dumps(previous) == PyJson.Dumps(record), $"conflicting {kind} {key}");
        else table[key] = record;
    }

    static string Name(object? value, string label) => value is string s && !string.IsNullOrWhiteSpace(s) && !s.Any(char.IsControl)
        ? s : throw new InvalidDataException($"invalid {label}");

    static (string Name, PyObject Tree) Reference(object? value, string type, string key, string where)
    {
        if (value is not PyObject p || p.Get("$ref") is not PyObject r || r.Get("type") is not string actual ||
            actual.Split('.').Last() != type || p.Get("fields") is not PyObject tree)
            throw new InvalidDataException($"{where}: missing or unsupported {type} PPtr or fields");
        var name = Name(r.Get("name"), $"{where} {type} name");
        Require(p.Get(key) as string == name && tree.Get("m_Name") as string == name, $"{where}: conflicting {type} name {name}");
        return (name, tree);
    }

    static bool Flag(PyObject o, string key, bool? fallback = null) => o.Get(key, fallback) switch
    {
        true or 1L or 1 => true,
        false or 0L or 0 => false,
        _ => throw new InvalidDataException($"invalid {key} flag"),
    };

    static double Number(object? v, string key) => v is double or float or long or int && double.IsFinite(Convert.ToDouble(v))
        ? Convert.ToDouble(v) : throw new InvalidDataException($"invalid {key} number");

    static int Index(object? value, int length, string key)
    {
        var i = Long(value);
        Require(i >= 0 && i < length, $"{key} index {i} outside [0,{length})");
        return (int)i;
    }

    static PyObject Data(object? wrapper) => Obj(Obj(wrapper).Get("data"));

    static PyObject Controller(PyObject tree, string name, PyObject[] nodes, string root, bool ui)
    {
        var strings = new Dictionary<long, string>();
        foreach (var pair in List(tree.Get("m_TOS")).Select(List))
            Require(pair.Count == 2 && strings.TryAdd(Long(pair[0]), Str(pair[1])), $"{name}: duplicate or invalid m_TOS entry");
        string Resolve(object? id) => Name(strings.GetValueOrDefault(Long(id)), $"{name} m_TOS[{id}]");
        var ctrl = Obj(tree.Get("m_Controller"));
        var layers = List(ctrl.Get("m_LayerArray")); var machines = List(ctrl.Get("m_StateMachineArray"));
        Require(layers.Count == 1 && machines.Count == 1, $"{name}: only one controller layer and state machine supported");
        var layer = Data(layers[0]); var sm = Data(machines[0]);
        Require(Long(layer.Get("m_StateMachineIndex")) == 0, $"{name}: bad state machine index");
        var rawStates = List(sm.Get("m_StateConstantArray"));
        var initial = Index(sm.Get("m_DefaultState"), rawStates.Count, $"{name} default state");
        // Binding paths are relative to this Animator, not to the prefab. Index its subtree once.
        var targets = nodes.Select(n => (Node: n, Path: Str(n.Get("path"))))
            .Where(t => t.Path == root || t.Path.StartsWith(root + "/", StringComparison.Ordinal))
            .Select(t => (t.Node, Path: t.Path == root ? "" : t.Path[(root.Length + 1)..]))
            .ToLookup(t => (long)Crc(t.Path));
        // Like nnnotes _rel_table: paths relative to any ancestor (not only the Animator) as a second candidate tier.
        var nodeByRelative = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var node in nodes)
        {
            var parts = Str(node.Get("path")).Split('/');
            for (var i = 1; i < parts.Length; i++)
            {
                var rel = string.Join('/', parts[i..]);
                nodeByRelative.TryAdd(rel, node);
            }
        }
        var relTargets = nodeByRelative.ToLookup(pair => (long)Crc(pair.Key), pair => (Node: pair.Value, Path: pair.Key));
        var clips = new List<object?>(); var byName = new PyObject();
        foreach (var pointer in List(tree.Get("m_AnimationClips")))
        {
            var (id, fields) = Reference(pointer, "AnimationClip", "clip", name);
            var clip = Clip(fields, id, targets, relTargets);
            Add(byName, id, clip, $"{name} clip");
            clips.Add(clip); // repeated slots still have a distinct m_ClipID
        }
        var parameters = new List<object?>(); var parameterNames = new HashSet<string>(StringComparer.Ordinal);
        if (ctrl.Get("m_Values") is PyObject values && values.ContainsKey("data"))
            foreach (var p in List(Data(values).Get("m_ValueArray")).Select(Obj))
            {
                var id = Resolve(p.Get("m_ID")); var type = Long(p.Get("m_Type"));
                Require(!ui && type is 1 or 3 or 4 or 9 && parameterNames.Add(id), $"{name}: unsupported or duplicate parameter {id}");
                parameters.Add(new PyObject { ["name"] = id, ["type"] = type, ["index"] = Long(p.Get("m_Index")) });
            }
        List<object?> Transitions(object? raw)
        {
            var result = new List<object?>();
            foreach (var t in List(raw).Select(Data))
            {
                Require(!ui && Long(t.Get("m_InterruptionSource", 0L)) == 0, $"{name}: unsupported transitions");
                var conditions = new List<object?>();
                foreach (var x in List(t.Get("m_ConditionConstantArray")).Select(Data))
                {
                    var key = Resolve(x.Get("m_EventID")); var mode = Long(x.Get("m_ConditionMode"));
                    Require(parameterNames.Contains(key) && mode is 1 or 2 or 3 or 4 or 6 or 7, $"{name}: invalid condition {key}");
                    conditions.Add(new PyObject { ["mode"] = mode, ["event"] = key, ["threshold"] = Number(x.Get("m_EventThreshold"), key), ["exitTime"] = Number(x.Get("m_ExitTime"), key) });
                }
                result.Add(new PyObject
                {
                    ["destination"] = Index(t.Get("m_DestinationState"), rawStates.Count, $"{name} transition"),
                    ["name"] = strings.GetValueOrDefault(Long(t.Get("m_ID"))) ?? t["m_ID"],
                    ["duration"] = Number(t.Get("m_TransitionDuration"), name),
                    ["offset"] = Number(t.Get("m_TransitionOffset"), name),
                    ["exitTime"] = Number(t.Get("m_ExitTime"), name),
                    ["hasExitTime"] = Flag(t, "m_HasExitTime"),
                    ["fixedDuration"] = Flag(t, "m_HasFixedDuration"),
                    ["canTransitionToSelf"] = Flag(t, "m_CanTransitionToSelf"),
                    ["conditions"] = conditions,
                });
            }
            return result;
        }
        var states = new List<object?>(); var names = new HashSet<string>(StringComparer.Ordinal);
        foreach (var state in rawStates.Select(Data))
        {
            var id = Resolve(state.Get("m_NameID"));
            Require(names.Add(id), $"{name}: duplicate state {id}");
            Require(Number(state.Get("m_CycleOffset"), id) == 0 && !Flag(state, "m_Mirror") &&
                Long(state.Get("m_SpeedParamID")) == 0 && Long(state.Get("m_TimeParamID")) == 0 &&
                Long(state.Get("m_CycleOffsetParamID")) == 0 && Long(state.Get("m_MirrorParamID", 0L)) == 0,
                $"{name}.{id}: unsupported state settings");
            var trees = List(state.Get("m_BlendTreeConstantArray")); var motions = new List<object?>();
            Require(trees.Count <= 1, $"{name}.{id}: multiple blend trees");
            if (trees.Count == 1)
            {
                var leaves = List(Data(trees[0]).Get("m_NodeArray"));
                Require(leaves.Count == 1, $"{name}.{id}: unsupported blend tree");
                var leaf = Data(leaves[0]); var children = List(leaf.Get("m_ChildIndices"));
                Require(children.Count == 0, $"{name}.{id}: unsupported blend tree children");
                var slot = Long(leaf.Get("m_ClipID"));
                if (slot != uint.MaxValue)
                    motions.Add(new List<object?> { new PyObject
                    {
                        ["clip"] = Index(slot, clips.Count, $"{name}.{id} clip"), ["duration"] = Number(leaf.Get("m_Duration"), id),
                        ["blendType"] = Long(leaf.Get("m_BlendType")), ["children"] = children,
                    } });
            }
            states.Add(new PyObject
            {
                ["name"] = id,
                ["path"] = strings.GetValueOrDefault(Long(state.Get("m_FullPathID"))),
                ["speed"] = Number(state.Get("m_Speed"), id),
                ["cycleOffset"] = state["m_CycleOffset"],
                ["loop"] = Flag(state, "m_Loop"),
                ["writeDefaultValues"] = Flag(state, "m_WriteDefaultValues"),
                ["mirror"] = state["m_Mirror"],
                ["speedParam"] = state["m_SpeedParamID"],
                ["timeParam"] = state["m_TimeParamID"],
                ["blendTrees"] = motions,
                ["transitions"] = Transitions(state.Get("m_TransitionConstantArray")),
            });
        }
        var machine = new PyObject { ["defaultState"] = initial, ["states"] = states, ["anyStateTransitions"] = Transitions(sm.Get("m_AnyStateTransitionConstantArray")) };
        var layerRecord = new PyObject
        {
            ["name"] = strings.GetValueOrDefault(Long(layer.Get("m_Binding"))),
            ["stateMachine"] = layer["m_StateMachineIndex"],
            ["defaultWeight"] = Number(layer.Get("m_DefaultWeight"), name),
            ["blending"] = Long(layer.Get("(int&)m_LayerBlendingMode")),
        };
        return new PyObject
        {
            ["controller"] = name,
            ["name"] = name,
            ["clips"] = clips,
            ["layers"] = new List<object?> { layerRecord },
            ["stateMachines"] = new List<object?> { machine },
            ["parameters"] = parameters,
            ["defaultValues"] = ctrl.Get("m_DefaultValues"),
        };
    }

    static PyObject UiController(PyObject controller)
    {
        var machine = Obj(List(controller["stateMachines"])[0]); var clips = List(controller["clips"]);
        var states = new List<object?>();
        foreach (var state in List(machine["states"]).Select(Obj))
        {
            var trees = List(state["blendTrees"]);
            var clip = trees.Count == 0 ? null : Obj(clips[(int)Long(Obj(List(trees[0])[0])["clip"])])["clip"];
            states.Add(new PyObject { ["name"] = state["name"], ["speed"] = state["speed"], ["loop"] = state["loop"], ["cycleOffset"] = state["cycleOffset"], ["clip"] = clip });
        }
        return new PyObject { ["name"] = controller["name"], ["defaultState"] = Obj(states[(int)Long(machine["defaultState"])])["name"], ["states"] = states };
    }

    static readonly string[] RectProperties = ["m_AnchoredPosition.x", "m_AnchoredPosition.y", "m_SizeDelta.x", "m_SizeDelta.y",
        "m_AnchorMin.x", "m_AnchorMin.y", "m_AnchorMax.x", "m_AnchorMax.y", "m_Pivot.x", "m_Pivot.y"];
    static readonly string[] EngineProperties = ["m_IsActive", "m_Enabled", "m_Alpha", "m_Color.r", "m_Color.g", "m_Color.b", "m_Color.a",
        "m_Size.x", "m_Size.y", "m_FlipX", "m_FlipY", "m_SortingOrder", "looping"];
    static uint Crc(string text) => ~BinaryTools.Crc32(Encoding.UTF8.GetBytes(text));

    static PyObject Binding(PyObject b, ILookup<long, (PyObject Node, string Path)> targets,
        ILookup<long, (PyObject Node, string Path)> relTargets, string name)
    {
        var pathCrc = Long(b.Get("path")); var attr = Long(b.Get("attribute")); var type = Long(b.Get("typeID"));
        var pptr = Flag(b, "isPPtrCurve");
        Require(!Flag(b, "isIntCurve") && !Flag(b, "isSerializeReferenceCurve", false) &&
            (!pptr || (type == 212 && attr == 0)), $"{name}: unsupported binding kind");
        var paths = targets[pathCrc].ToArray();
        Require(paths.Length <= 1, $"{name}: unresolved or ambiguous binding path CRC {pathCrc}");
        PyObject? target; string path; bool unresolved = false;
        if (paths.Length == 1) (target, path) = paths[0];
        else
        {
            // nnnotes bind_clip/_resolve: outside root's subtree, keep a unique path from the wider relative-path
            // tier (objects parented below root at runtime); a path absent from the prefab is ignored by Unity.
            var tier = relTargets[pathCrc].ToArray();
            if (tier.Length == 1) (target, path) = tier[0];
            else { target = null; path = $"#unresolved/{pathCrc}"; unresolved = true; }
        }
        var cls = type switch
        {
            1 => "GameObject",
            4 => "Transform",
            212 => "SpriteRenderer",
            224 => "RectTransform",
            225 => "CanvasGroup",
            198 => "ParticleSystem",
            114 => Name(Obj(Obj(b.Get("script")).Get("$ref")).Get("name"), $"{name} script").Split('.').Last(),
            _ => throw new InvalidDataException($"{name}: unsupported binding class {type}"),
        };
        var result = new PyObject { ["path"] = path, ["typeID"] = type, ["class"] = cls };
        if (unresolved) result["unresolved"] = true;
        if (pptr)
        {
            result["attribute"] = null; result["attributeCrc"] = attr; result["pptr"] = true;
        }
        else if (type == 4)
        {
            result["attribute"] = attr switch
            {
                1 => "m_LocalPosition",
                2 => "m_LocalRotation",
                3 => "m_LocalScale",
                4 => "localEulerAnglesRaw",
                _ => throw new InvalidDataException($"{name}: unsupported Transform binding {attr}"),
            };
            result["curves"] = attr == 2 ? 4L : 3L;
        }
        else
        {
            var fields = target == null ? Enumerable.Empty<string>() : List(target["components"]).Select(Obj)
                .Where(c => (c.Get("class") as string ?? c.Get("type") as string)?.Split('.').Last() == cls)
                .SelectMany(c => FlatNames(c.Get("fields")));
            var hits = RectProperties.Concat(EngineProperties).Concat(fields).Distinct(StringComparer.Ordinal).Where(k => Crc(k) == attr).ToArray();
            if (unresolved) result["attribute"] = hits.Length == 1 ? hits[0] : $"crc_{attr}";
            else
            {
                Require(hits.Length == 1, $"{name}: unresolved or ambiguous {cls} attribute CRC {attr}");
                result["attribute"] = hits[0];
            }
        }
        return result;
    }

    static PyObject Clip(PyObject tree, string name, ILookup<long, (PyObject Node, string Path)> targets,
        ILookup<long, (PyObject Node, string Path)> relTargets)
    {
        Require(!Flag(tree, "m_Legacy") && !Flag(tree, "m_Compressed"), $"{name}: legacy/compressed clip");
        var muscle = Obj(tree.Get("m_MuscleClip")); var data = Data(muscle.Get("m_Clip"));
        Require(Number(muscle.Get("m_StartTime"), name) == 0 && Number(muscle.Get("m_StopTime"), name) >= 0 &&
            Number(muscle.Get("m_CycleOffset"), name) == 0, $"{name}: unsupported clip time or cycle offset");
        var dense = Obj(data.Get("m_DenseClip")); var streamed = Obj(data.Get("m_StreamedClip"));
        Require(Long(dense.Get("m_CurveCount")) == 0 && List(dense.Get("m_SampleArray")).Count == 0, $"{name}: dense curves not supported");
        var constants = List(Obj(data.Get("m_ConstantClip")).Get("data"));
        foreach (var v in constants) Number(v, name);
        var cbc = Obj(tree.Get("m_ClipBindingConstant"));
        var bindings = List(cbc.Get("genericBindings")).Select(b => Binding(Obj(b), targets, relTargets, name)).ToArray();
        Require(bindings.Select(b => (b["path"], b["class"], b["attribute"])).Distinct().Count() == bindings.Length,
            $"{name}: duplicate curve binding");
        var count = Long(streamed.Get("curveCount")); var discrete = Long(streamed.Get("discreteCurveCount", 0L));
        var widths = bindings.SelectMany(b => Enumerable.Repeat(b, (int)Long(b.Get("curves", 1L)))).ToArray();
        Require(count >= 0 && discrete >= 0 && count + discrete + constants.Count == widths.Length &&
            widths.Count(b => b.ContainsKey("pptr")) == discrete && !widths.TakeLast(constants.Count).Any(b => b.ContainsKey("pptr")),
            $"{name}: curve count does not match bindings");
        var mapping = List(cbc.Get("pptrCurveMapping", new List<object?>()));
        Require(discrete != 0 || mapping.Count == 0, $"{name}: invalid PPtr mapping");
        var words = List(streamed.Get("data"));
        Require(words.All(word => Long(word) is >= 0 and <= uint.MaxValue), $"{name}: invalid streamed clip word");
        var frames = Live2DExporter.StreamedFrames(words);
        var seen = new bool[widths.Length - constants.Count]; double last = double.NegativeInfinity;
        foreach (var frame in frames.Select(List))
        {
            var time = Number(frame[0], name);
            Require(time > last, $"{name}: unordered streamed frames"); last = time;
            var indices = new HashSet<int>();
            foreach (var key in List(frame[1]).Select(List))
            {
                var index = Index(key[0], seen.Length, $"{name} curve");
                Require(indices.Add(index), $"{name}: duplicate streamed key {index}");
                seen[index] = true;
                for (var j = 1; j < 5; j++) Number(key[j], name);
                if (widths[index].ContainsKey("pptr"))
                {
                    var value = Number(key[4], name);
                    // Negative indices represent a null sprite in animDiscrete.
                    Require(value == Math.Truncate(value) && value < mapping.Count, $"{name}: invalid PPtr index");
                }
            }
        }
        Require(seen.All(v => v), $"{name}: missing streamed keys");
        var stream = new PyObject { ["curveCount"] = count, ["frames"] = frames };
        if (discrete > 0) stream["discreteCurveCount"] = discrete;
        var result = new PyObject
        {
            ["clip"] = name,
            ["sampleRate"] = Number(tree.Get("m_SampleRate"), name),
            ["wrapMode"] = Long(tree.Get("m_WrapMode")),
            ["startTime"] = muscle["m_StartTime"],
            ["stopTime"] = muscle["m_StopTime"],
            ["loopTime"] = Flag(muscle, "m_LoopTime"),
            ["cycleOffset"] = muscle["m_CycleOffset"],
            ["events"] = List(tree.Get("m_Events")),
            ["bindings"] = bindings.Cast<object?>().ToList(),
            ["streamed"] = stream,
            ["dense"] = new PyObject
            {
                ["curveCount"] = dense["m_CurveCount"],
                ["frameCount"] = Long(dense.Get("m_FrameCount")),
                ["sampleRate"] = Number(dense.Get("m_SampleRate"), name),
                ["beginTime"] = Number(dense.Get("m_BeginTime"), name),
                ["samples"] = dense["m_SampleArray"]
            },
            ["constant"] = constants,
        };
        if (discrete > 0) result["pptrCurveMapping"] = mapping;
        return result;
    }

    static PyObject UiClip(PyObject clip)
    {
        var name = Str(clip["clip"]); var stream = Obj(clip["streamed"]);
        Require(List(clip["events"]).Count == 0 && !stream.ContainsKey("discreteCurveCount"), $"{name}: UI events/discrete curves not supported");
        var props = new List<string>(); var keptSlots = new List<int>(); var slot = 0;
        foreach (var binding in List(clip["bindings"]).Select(Obj))
        {
            var width = (int)Long(binding.Get("curves", 1L));
            if (binding.Get("unresolved") is true) { slot += width; continue; }
            Require(Str(binding["path"]) == "", $"{name}: UI binding below animated root");
            var attr = Str(binding["attribute"]);
            switch (Long(binding["typeID"]))
            {
                case 224 when RectProperties.Contains(attr): props.Add($"RectTransform.{attr}"); keptSlots.Add(slot); break;
                case 225 when attr == "m_Alpha": props.Add("CanvasGroup.m_Alpha"); keptSlots.Add(slot); break;
                case 4 when attr == "localEulerAnglesRaw":
                    props.AddRange(["Transform.localEulerAngles.x", "Transform.localEulerAngles.y", "Transform.localEulerAngles.z"]);
                    keptSlots.Add(slot); keptSlots.Add(slot + 1); keptSlots.Add(slot + 2);
                    break;
                default: throw new InvalidDataException($"{name}: unsupported UI binding {binding["class"]}.{attr}");
            }
            slot += width;
        }
        Require(props.Distinct(StringComparer.Ordinal).Count() == props.Count, $"{name}: duplicate UI binding");
        var curves = new PyObject(); var count = (int)Long(stream["curveCount"]);
        var keys = Enumerable.Range(0, count).Select(_ => new List<object?>()).ToArray();
        foreach (var frame in List(stream["frames"]).Select(List))
            foreach (var key in List(frame[1]).Select(List))
                keys[(int)Long(key[0])].Add(new List<object?> { frame[0], key[1], key[2], key[3], key[4] });
        var constants = List(clip["constant"]);
        for (var i = 0; i < props.Count; i++)
        {
            var curveSlot = keptSlots[i];
            curves[props[i]] = curveSlot < count ? new PyObject { ["keys"] = keys[curveSlot] } : new PyObject { ["constant"] = constants[curveSlot - count] };
        }
        return new PyObject
        {
            ["name"] = name,
            ["sampleRate"] = clip["sampleRate"],
            ["startTime"] = clip["startTime"],
            ["stopTime"] = clip["stopTime"],
            ["loopTime"] = clip["loopTime"],
            ["events"] = clip["events"],
            ["curves"] = curves
        };
    }
}
