using System.Globalization;
using System.Text;
using System.Text.Json;
using Xunit;

namespace MoenotesAssets.Tests;

public sealed class PyJsonFloatTests
{
    [Fact]
    public void Float32UsesShortestRoundTripAndLeavesDoublesUntouched()
    {
        Assert.Equal("0.2", PyJson.Dumps(0.2f));
        Assert.Equal("2.8", PyJson.Dumps(2.8f));
        Assert.Equal("0", PyJson.Dumps(0f));
        Assert.Equal("0.20000000298023224", PyJson.Dumps((double)0.2f));
        Assert.Equal("0.3", PyJson.Dumps(0.3f));
        Assert.Equal("0.3", PyJson.Dumps(0.3));
        Assert.Throws<InvalidDataException>(() => PyJson.Dumps(float.NaN));
        Assert.Equal("1e999", PyJson.Dumps(float.PositiveInfinity));
    }

    [Fact]
    public void Binary32BitPatternsRoundTripExactlyThroughPyJson()
    {
        var samples = new List<float>
        {
            0f, -0.0f, 0.2f, 2.8f, float.Epsilon, -float.Epsilon,
            float.MaxValue, float.MinValue, 1e-38f, 3.4028233e38f, 16777216f, 0.1f, 1.5f, -123.456f,
        };
        var rng = new Random(20261225);
        Span<byte> bytes = stackalloc byte[4];
        while (samples.Count < 6000)
        {
            rng.NextBytes(bytes);
            var bits = BitConverter.ToInt32(bytes);
            var value = BitConverter.Int32BitsToSingle(bits);
            if (float.IsFinite(value)) samples.Add(value);
        }
        foreach (var value in samples)
        {
            var expected = BitConverter.SingleToInt32Bits(value);
            var text = PyJson.Dumps(new PyObject { ["v"] = value });
            var numberText = text[5..^1];
            Assert.Equal(expected, BitConverter.SingleToInt32Bits(float.Parse(numberText, NumberStyles.Float, CultureInfo.InvariantCulture)));
            using var doc = JsonDocument.Parse(text);
            Assert.Equal(expected, BitConverter.SingleToInt32Bits(doc.RootElement.GetProperty("v").GetSingle()));
        }
    }
}
