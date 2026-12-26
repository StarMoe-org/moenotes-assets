using System.Text;
using MoenotesAssets;
using Xunit;
using static MoenotesAssets.UnityTree;

namespace MoenotesAssets.Tests;

public sealed class StoryAnimationRecordsTests
{
    static List<object?> Items(params object?[] values) => [.. values];
    static PyObject Wrap(object data) => new() { ["data"] = data };
    static long Bits(float value) => BitConverter.SingleToUInt32Bits(value);
    static long Crc(string text) => ~BinaryTools.Crc32(Encoding.UTF8.GetBytes(text));
    static PyObject Pointer(string kind, string key, string name, PyObject fields) => new()
    {
        ["$ref"] = new PyObject { ["type"] = "UnityEngine." + kind, ["name"] = name },
        [key] = name,
        ["fields"] = fields,
    };
    static PyObject Binding(long type, long attribute, string path = "") => new()
    {
        ["path"] = Crc(path),
        ["attribute"] = attribute,
        ["typeID"] = type,
        ["isPPtrCurve"] = 0L,
        ["isIntCurve"] = 0L,
    };

    sealed class Fixture
    {
        public PyObject Component, Fields, Controller, Clip, State, Machine, Leaf, Stream, Bindings;
        public Fixture(string controller = "Fixture", double value = 8.25)
        {
            Stream = new PyObject
            {
                ["curveCount"] = 1L,
                ["discreteCurveCount"] = 0L,
                ["data"] = Items(
                Bits(-float.MaxValue), 1L, 0L, Bits(0), Bits(0), Bits(0), Bits(0.75f),
                Bits(0.5f), 1L, 0L, Bits(2), Bits(-1), Bits(3), Bits(0.5f), Bits(float.PositiveInfinity), 0L)
            };
            Bindings = new PyObject { ["genericBindings"] = Items(Binding(225, Crc("m_Alpha")), Binding(224, Crc("m_SizeDelta.x")), Binding(4, 4)) };
            Clip = new PyObject
            {
                ["m_Name"] = "Sample",
                ["m_Legacy"] = false,
                ["m_Compressed"] = false,
                ["m_Events"] = Items(),
                ["m_SampleRate"] = 24.0,
                ["m_WrapMode"] = 0L,
                ["m_ClipBindingConstant"] = Bindings,
                ["m_MuscleClip"] = new PyObject
                {
                    ["m_StartTime"] = 0.0,
                    ["m_StopTime"] = 2.0,
                    ["m_LoopTime"] = true,
                    ["m_CycleOffset"] = 0.0,
                    ["m_Clip"] = Wrap(new PyObject
                    {
                        ["m_StreamedClip"] = Stream,
                        ["m_ConstantClip"] = Wrap(Items(value, 0.0, 0.0, -4.5)),
                        ["m_DenseClip"] = new PyObject
                        {
                            ["m_CurveCount"] = 0L,
                            ["m_FrameCount"] = 0L,
                            ["m_SampleRate"] = 0.0,
                            ["m_BeginTime"] = 0.0,
                            ["m_SampleArray"] = Items()
                        },
                    }),
                },
            };
            Leaf = new PyObject { ["m_ClipID"] = 0L, ["m_ChildIndices"] = Items(), ["m_BlendType"] = 0L, ["m_Duration"] = 2.0 };
            State = new PyObject
            {
                ["m_NameID"] = 23L,
                ["m_FullPathID"] = 37L,
                ["m_Speed"] = -1.5,
                ["m_CycleOffset"] = 0.0,
                ["m_Loop"] = true,
                ["m_Mirror"] = false,
                ["m_WriteDefaultValues"] = false,
                ["m_SpeedParamID"] = 0L,
                ["m_TimeParamID"] = 0L,
                ["m_CycleOffsetParamID"] = 0L,
                ["m_TransitionConstantArray"] = Items(),
                ["m_BlendTreeConstantArray"] = Items(Wrap(new PyObject { ["m_NodeArray"] = Items(Wrap(Leaf)) })),
            };
            var resting = Obj(PyJson.Parse(PyJson.Minified(State)));
            resting["m_NameID"] = 25L; resting["m_BlendTreeConstantArray"] = Items();
            Machine = new PyObject { ["m_DefaultState"] = 1L, ["m_StateConstantArray"] = Items(Wrap(resting), Wrap(State)), ["m_AnyStateTransitionConstantArray"] = Items() };
            Controller = new PyObject
            {
                ["m_Name"] = controller,
                ["m_TOS"] = Items(Items(23L, "Run"), Items(25L, "Rest"), Items(37L, "Layer.Run"), Items(47L, "Layer")),
                ["m_AnimationClips"] = Items(Pointer("AnimationClip", "clip", "Sample", Clip)),
                ["m_Controller"] = new PyObject
                {
                    ["m_LayerArray"] = Items(Wrap(new PyObject
                    {
                        ["m_StateMachineIndex"] = 0L,
                        ["m_Binding"] = 47L,
                        ["m_DefaultWeight"] = 1.0,
                        ["(int&)m_LayerBlendingMode"] = 0L
                    })),
                    ["m_StateMachineArray"] = Items(Wrap(Machine)),
                    ["m_Values"] = Wrap(new PyObject { ["m_ValueArray"] = Items() }),
                    ["m_DefaultValues"] = new PyObject(),
                },
            };
            Fields = new PyObject
            {
                ["m_Controller"] = Pointer("AnimatorController", "controller", controller, Controller),
                ["m_Enabled"] = 1L,
                ["m_UpdateMode"] = 0L,
                ["m_CullingMode"] = 0L,
                ["m_KeepAnimatorStateOnDisable"] = false,
                ["m_ApplyRootMotion"] = false
            };
            Component = new PyObject { ["type"] = "Animator", ["fields"] = Fields };
            foreach (var (k, v) in Fields) Component[k] = v;
        }
    }

    static PyObject Doc(params Fixture[] fixtures) => new()
    {
        ["nodes"] = fixtures.Select((f, i) => (object?)new PyObject { ["path"] = $"Root{i}", ["components"] = Items(f.Component) }).ToList(),
    };

    [Fact]
    public void ProjectsBothShapesAndRetainsOriginalFields()
    {
        var f = new Fixture(); var doc = Doc(f); var before = PyJson.Dumps(f.Fields);
        StoryAnimationRecords.Project(doc);
        Assert.Equal(before, PyJson.Dumps(f.Component["fields"]));
        Assert.Equal("""{"controller":"Fixture","enabled":true,"updateMode":0,"keepStateOnDisable":false}""", PyJson.Dumps(f.Component["uiAnimator"]));
        var ctrl = Obj(Obj(doc["controllers"])["Fixture"]); var states = List(ctrl["states"]);
        Assert.Equal("Run", ctrl["defaultState"]); Assert.Null(Obj(states[0])["clip"]);
        Assert.Equal("Sample", Obj(states[1])["clip"]); Assert.Equal(-1.5, Obj(states[1])["speed"]);
        var curves = Obj(Obj(Obj(doc["clips"])["Fixture/Sample"])["curves"]);
        Assert.Equal(5, curves.Count); Assert.Equal(8.25, Obj(curves["RectTransform.m_SizeDelta.x"])["constant"]);
        Assert.Equal(-4.5, Obj(curves["Transform.localEulerAngles.z"])["constant"]);
        var keys = List(Obj(curves["CanvasGroup.m_Alpha"])["keys"]);
        Assert.Equal(2, keys.Count); Assert.Equal("[0.5,2,-1,3,0.5]", PyJson.Dumps(keys[1]));
        var raw = Obj(f.Component["m_Controller"]); var clip = Obj(Assert.Single(List(raw["clips"])));
        Assert.Equal("Fixture", raw["controller"]); Assert.Equal("Sample", clip["clip"]);
        Assert.Equal("localEulerAnglesRaw", Obj(List(clip["bindings"])[2])["attribute"]);
        Assert.Equal(2, List(Obj(clip["streamed"])["frames"]).Count);
        Assert.Equal(1, Obj(Assert.Single(List(raw["stateMachines"])))["defaultState"]);
        var serialized = PyJson.Dumps(doc); StoryAnimationRecords.Project(doc);
        Assert.Equal(serialized, PyJson.Dumps(doc));
    }

    [Fact]
    public void MergesTablesAndScopesClipNamesPerController()
    {
        var a = new Fixture(); var b = new Fixture("Other", 1.0);
        var doc = Doc(a, new Fixture(), b);
        doc["controllers"] = new PyObject { ["Previous"] = new PyObject { ["name"] = "Previous" } };
        StoryAnimationRecords.Project(doc);
        Assert.Equal(3, Obj(doc["controllers"]).Count);
        var clips = Obj(doc["clips"]); Assert.Equal(2, clips.Count);
        Assert.NotEqual(PyJson.Dumps(clips["Fixture/Sample"]), PyJson.Dumps(clips["Other/Sample"]));
    }

    [Fact]
    public void RejectsConflictsBeforeChangingDocument()
    {
        var doc = Doc(new Fixture(), new Fixture(value: 1.0)); var json = PyJson.Dumps(doc);
        Assert.Contains("conflicting", Assert.Throws<InvalidDataException>(() => StoryAnimationRecords.Project(doc)).Message);
        Assert.Equal(json, PyJson.Dumps(doc));
        var other = Doc(new Fixture()); other["clips"] = new PyObject { ["Fixture/Sample"] = new PyObject { ["name"] = "Wrong" } };
        Assert.Contains("conflicting", Assert.Throws<InvalidDataException>(() => StoryAnimationRecords.Project(other)).Message);
        Assert.False(other.ContainsKey("controllers"));
    }

    [Fact]
    public void GenericOnlyResolvesDescendantRelativeToAnimatorAndDoesNotPolluteUiTables()
    {
        var f = new Fixture(); var doc = Doc(f);
        List(doc["nodes"]).Add(new PyObject { ["path"] = "Root0/Sub", ["components"] = Items() });
        List(f.Bindings["genericBindings"])[0] = Binding(1, Crc("m_IsActive"), "Sub");
        Assert.Contains("below animated root", Assert.Throws<InvalidDataException>(() => StoryAnimationRecords.Project(doc)).Message);
        StoryAnimationRecords.Project(doc, ui: false);
        Assert.False(doc.ContainsKey("clips")); Assert.False(doc.ContainsKey("controllers")); Assert.False(f.Component.ContainsKey("uiAnimator"));
        var clip = Obj(Assert.Single(List(Obj(f.Component["m_Controller"])["clips"])));
        var binding = Obj(List(clip["bindings"])[0]); Assert.Equal("Sub", binding["path"]); Assert.Equal("m_IsActive", binding["attribute"]);
    }

    [Fact]
    public void UnresolvedBindingPathCrcKeepsMatchedBindingsAndStreamAlignment()
    {
        // Live JP failure: frame_letterbox_in binding path "Bottom" -> CRC 2398320530 absent under the Animator.
        Assert.Equal(2398320530L, Crc("Bottom"));
        var f = new Fixture(); var doc = Doc(f);
        List(f.Bindings["genericBindings"])[0] = Binding(225, Crc("m_Alpha"), "Bottom");
        StoryAnimationRecords.Project(doc, ui: false);

        var controller = Obj(f.Component["m_Controller"]);
        var clip = Obj(Assert.Single(List(controller["clips"])));
        var bindings = List(clip["bindings"]).Select(Obj).ToArray();
        Assert.Equal(3, bindings.Length);
        Assert.Equal(true, bindings[0]["unresolved"]);
        Assert.StartsWith("#unresolved/", StrOrNull(bindings[0]["path"]));
        Assert.Equal("m_Alpha", bindings[0]["attribute"]);
        // Valid matched bindings are never dropped or re-indexed.
        Assert.Equal("", bindings[1]["path"]);
        Assert.Equal("m_SizeDelta.x", bindings[1]["attribute"]);
        Assert.Equal("localEulerAnglesRaw", bindings[2]["attribute"]);
        Assert.Equal(4, List(clip["constant"]).Count);
    }

    [Fact]
    public void BindingPathOutsideAnimatorSubtreeUsesUniqueAncestorRelativeTier()
    {
        var f = new Fixture(); var doc = Doc(f);
        List(f.Bindings["genericBindings"])[0] = Binding(225, Crc("m_Alpha"), "Bottom");
        List(doc["nodes"]).Add(new PyObject { ["path"] = "Root0/Holder/Bottom", ["components"] = Items() });
        StoryAnimationRecords.Project(doc, ui: false);

        var clip = Obj(Assert.Single(List(Obj(f.Component["m_Controller"])["clips"])));
        var bindings = List(clip["bindings"]).Select(Obj).ToArray();
        Assert.Equal("Bottom", bindings[0]["path"]);
        Assert.False(bindings[0].ContainsKey("unresolved"));
        Assert.Equal("m_Alpha", bindings[0]["attribute"]);
    }

    [Fact]
    public void UiClipOmitsUnresolvedPathCurvesWithoutShiftingRemainingConstants()
    {
        var f = new Fixture(); var doc = Doc(f);
        List(f.Bindings["genericBindings"])[0] = Binding(225, Crc("m_Alpha"), "Bottom");
        StoryAnimationRecords.Project(doc, ui: true);

        var uiClip = Obj(Obj(doc["clips"])["Fixture/Sample"]);
        var curves = Obj(uiClip["curves"]);
        Assert.False(curves.ContainsKey("CanvasGroup.m_Alpha"));
        Assert.Equal(4, curves.Count);
        Assert.Equal(8.25, Obj(curves["RectTransform.m_SizeDelta.x"])["constant"]);
        Assert.Equal(-4.5, Obj(curves["Transform.localEulerAngles.z"])["constant"]);
    }

    static string? StrOrNull(object? value) => value as string;

    [Fact]
    public void GenericOnlyPreservesTriggerConditionsAndDiscreteNulls()
    {
        var f = new Fixture(); var doc = Doc(f);
        var binding = Binding(212, 0); binding["isPPtrCurve"] = 1L;
        List(f.Bindings["genericBindings"])[0] = binding;
        f.Bindings["pptrCurveMapping"] = Items(new PyObject { ["sprite"] = "Example" });
        f.Stream["discreteCurveCount"] = 1L; f.Stream["curveCount"] = 0L;
        List(f.Stream["data"])[6] = Bits(-1); List(f.Stream["data"])[13] = Bits(0);
        List(f.Controller["m_TOS"]).Add(Items(80L, "Reset"));
        Obj(f.Controller["m_Controller"])["m_Values"] = Wrap(new PyObject
        {
            ["m_ValueArray"] = Items(
            new PyObject { ["m_ID"] = 80L, ["m_Type"] = 9L, ["m_Index"] = 0L })
        });
        f.Machine["m_AnyStateTransitionConstantArray"] = Items(Wrap(new PyObject
        {
            ["m_DestinationState"] = 0L,
            ["m_ID"] = 0L,
            ["m_TransitionDuration"] = 0.0,
            ["m_TransitionOffset"] = 0.0,
            ["m_ExitTime"] = 0.0,
            ["m_HasExitTime"] = false,
            ["m_HasFixedDuration"] = true,
            ["m_CanTransitionToSelf"] = false,
            ["m_ConditionConstantArray"] = Items(Wrap(new PyObject
            {
                ["m_EventID"] = 80L,
                ["m_ConditionMode"] = 1L,
                ["m_EventThreshold"] = 0.0,
                ["m_ExitTime"] = 0.0
            })),
        }));
        StoryAnimationRecords.Project(doc, ui: false);
        var controller = Obj(f.Component["m_Controller"]); var clip = Obj(Assert.Single(List(controller["clips"])));
        Assert.Equal(1L, Obj(clip["streamed"])["discreteCurveCount"]);
        Assert.Equal(true, Obj(List(clip["bindings"])[0])["pptr"]);
        Assert.Equal(9L, Obj(Assert.Single(List(controller["parameters"])))["type"]);
        var machine = Obj(Assert.Single(List(controller["stateMachines"])));
        var transition = Obj(Assert.Single(List(machine["anyStateTransitions"])));
        Assert.Equal("Reset", Obj(Assert.Single(List(transition["conditions"])))["event"]);
    }

    [Theory]
    [InlineData("missing fields")]
    [InlineData("unsupported controller")]
    [InlineData("missing name")]
    [InlineData("default state")]
    [InlineData("motion index")]
    [InlineData("blend tree")]
    [InlineData("transitions")]
    [InlineData("parameter")]
    [InlineData("compressed")]
    [InlineData("stream end")]
    [InlineData("curve index")]
    [InlineData("binding count")]
    [InlineData("duplicate property")]
    [InlineData("unknown property")]
    [InlineData("duplicate component")]
    public void RejectsMalformedOrUnsupportedRecords(string failure)
    {
        var f = new Fixture(); var doc = Doc(f);
        switch (failure)
        {
            case "missing fields": Obj(f.Fields["m_Controller"])["fields"] = null; break;
            case "unsupported controller": Obj(Obj(f.Fields["m_Controller"])["$ref"])["type"] = "AnimatorOverrideController"; break;
            case "missing name": f.State["m_NameID"] = 0L; break;
            case "default state": f.Machine["m_DefaultState"] = 2L; break;
            case "motion index": f.Leaf["m_ClipID"] = -1L; break;
            case "blend tree": f.Leaf["m_ChildIndices"] = Items(0L); break;
            case "transitions": f.State["m_TransitionConstantArray"] = Items(Wrap(new PyObject())); break;
            case "parameter": f.State["m_TimeParamID"] = 1L; break;
            case "compressed": f.Clip["m_Compressed"] = true; break;
            case "stream end": List(f.Stream["data"])[^2] = Bits(1); break;
            case "curve index": List(f.Stream["data"])[2] = 1L; break;
            case "binding count": f.Stream["curveCount"] = 2L; break;
            case "duplicate property": List(f.Bindings["genericBindings"])[1] = Binding(225, Crc("m_Alpha")); break;
            case "unknown property": List(f.Bindings["genericBindings"])[1] = Binding(224, 123); break;
            case "duplicate component": List(Obj(List(doc["nodes"])[0])["components"]).Add(f.Component); break;
            default: throw new ArgumentOutOfRangeException(nameof(failure));
        }
        Assert.Throws<InvalidDataException>(() => StoryAnimationRecords.Project(doc));
        Assert.False(doc.ContainsKey("controllers")); Assert.False(f.Component.ContainsKey("uiAnimator"));
    }
}
