#include <cmath>
#include <iomanip>
#include <iostream>
#include <numeric>
#include <sstream>
#include <stdexcept>
#include <string>

#include <essentia/algorithmfactory.h>
#include <essentia/essentiamath.h>
#include <essentia/scheduler/network.h>
#include <essentia/streaming/algorithms/poolstorage.h>

using essentia::Pool;
using essentia::Real;
using essentia::scheduler::Network;
using essentia::streaming::Algorithm;
using essentia::streaming::AlgorithmFactory;
using std::cerr;
using std::cout;
using std::endl;
using std::string;
using std::vector;

namespace {

constexpr int kSampleRate = 44100;
constexpr int kFrameSize = 4096;
constexpr int kHopSize = 2048;
constexpr int kZeroPadding = 0;

string jsonEscape(const string& value) {
  std::ostringstream escaped;
  for (char ch : value) {
    switch (ch) {
      case '\\':
        escaped << "\\\\";
        break;
      case '"':
        escaped << "\\\"";
        break;
      case '\b':
        escaped << "\\b";
        break;
      case '\f':
        escaped << "\\f";
        break;
      case '\n':
        escaped << "\\n";
        break;
      case '\r':
        escaped << "\\r";
        break;
      case '\t':
        escaped << "\\t";
        break;
      default:
        escaped << ch;
        break;
    }
  }
  return escaped.str();
}

Real computeReplayGain(const string& filename, Pool& pool) {
  AlgorithmFactory& factory = AlgorithmFactory::instance();

  Algorithm* audio = factory.create(
      "EqloudLoader",
      "filename", filename,
      "sampleRate", kSampleRate,
      "downmix", "mix");

  Algorithm* replayGain = factory.create("ReplayGain", "applyEqloud", false);

  audio->output("audio") >> replayGain->input("signal");
  replayGain->output("replayGain") >> PC(pool, "metadata.audio_properties.replay_gain");

  Network(audio).run();

  return pool.value<Real>("metadata.audio_properties.replay_gain");
}

Real computeTuningFrequency(const string& filename, Real replayGain, Pool& pool) {
  AlgorithmFactory& factory = AlgorithmFactory::instance();

  Algorithm* audio = factory.create(
      "EasyLoader",
      "filename", filename,
      "sampleRate", kSampleRate,
      "replayGain", replayGain,
      "downmix", "mix");

  Algorithm* frameCutter = factory.create(
      "FrameCutter",
      "frameSize", kFrameSize,
      "hopSize", kHopSize,
      "silentFrames", "noise",
      "startFromZero", false);

  Algorithm* window = factory.create(
      "Windowing",
      "type", "blackmanharris62",
      "zeroPadding", kZeroPadding);

  Algorithm* spectrum = factory.create("Spectrum");

  Algorithm* spectralPeaks = factory.create(
      "SpectralPeaks",
      "sampleRate", kSampleRate,
      "maxPeaks", 10000,
      "maxFrequency", 5000.0,
      "minFrequency", 40.0,
      "magnitudeThreshold", 0.00001,
      "orderBy", "magnitude");

  Algorithm* tuningFrequency = factory.create("TuningFrequency", "resolution", 1.0);

  audio->output("audio") >> frameCutter->input("signal");
  frameCutter->output("frame") >> window->input("frame");
  window->output("frame") >> spectrum->input("frame");
  spectrum->output("spectrum") >> spectralPeaks->input("spectrum");
  spectralPeaks->output("frequencies") >> tuningFrequency->input("frequencies");
  spectralPeaks->output("magnitudes") >> tuningFrequency->input("magnitudes");
  tuningFrequency->output("tuningFrequency") >> PC(pool, "tonal.tuning_freq");
  tuningFrequency->output("tuningCents") >> PC(pool, "tonal.tuning_cents");

  Network(audio).run();

  const vector<Real>& tuningValues = pool.value<vector<Real>>("tonal.tuning_freq");
  if (tuningValues.empty()) {
    throw std::runtime_error("Essentia did not produce any tuning frequency values.");
  }

  return essentia::mean(tuningValues);
}

void computeKey(const string& filename, Real replayGain, Real tuningFrequency, Pool& pool) {
  AlgorithmFactory& factory = AlgorithmFactory::instance();

  Algorithm* audio = factory.create(
      "EasyLoader",
      "filename", filename,
      "sampleRate", kSampleRate,
      "replayGain", replayGain,
      "downmix", "mix");

  Algorithm* frameCutter = factory.create(
      "FrameCutter",
      "frameSize", kFrameSize,
      "hopSize", kHopSize,
      "silentFrames", "noise",
      "startFromZero", false);

  Algorithm* window = factory.create(
      "Windowing",
      "type", "blackmanharris62",
      "zeroPadding", kZeroPadding);

  Algorithm* spectrum = factory.create("Spectrum");

  Algorithm* spectralPeaks = factory.create(
      "SpectralPeaks",
      "sampleRate", kSampleRate,
      "maxPeaks", 10000,
      "maxFrequency", 5000.0,
      "minFrequency", 40.0,
      "magnitudeThreshold", 0.00001,
      "orderBy", "frequency");

  Algorithm* hpcp = factory.create(
      "HPCP",
      "size", 36,
      "referenceFrequency", tuningFrequency,
      "bandPreset", false,
      "minFrequency", 40.0,
      "maxFrequency", 5000.0,
      "weightType", "squaredCosine",
      "nonLinear", false,
      "windowSize", 4.0 / 3.0,
      "sampleRate", kSampleRate);

  Algorithm* key = factory.create(
      "Key",
      "numHarmonics", 4,
      "pcpSize", 36,
      "profileType", "temperley",
      "slope", 0.6,
      "usePolyphony", true,
      "useThreeChords", true);

  audio->output("audio") >> frameCutter->input("signal");
  frameCutter->output("frame") >> window->input("frame");
  window->output("frame") >> spectrum->input("frame");
  spectrum->output("spectrum") >> spectralPeaks->input("spectrum");
  spectralPeaks->output("frequencies") >> hpcp->input("frequencies");
  spectralPeaks->output("magnitudes") >> hpcp->input("magnitudes");
  hpcp->output("hpcp") >> key->input("pcp");
  key->output("key") >> PC(pool, "tonal.key");
  key->output("scale") >> PC(pool, "tonal.key_scale");
  key->output("strength") >> PC(pool, "tonal.key_strength");

  Network(audio).run();
}

}  // namespace

int main(int argc, char* argv[]) {
  if (argc != 2) {
    cerr << "Usage: essentia_detector.exe <audio_path>" << endl;
    return 1;
  }

  try {
    essentia::init();

    const string filename = argv[1];
    Pool pool;

    const Real replayGain = computeReplayGain(filename, pool);
    const Real tuningFrequency = computeTuningFrequency(filename, replayGain, pool);
    computeKey(filename, replayGain, tuningFrequency, pool);

    const string key = pool.value<string>("tonal.key");
    const string scale = pool.value<string>("tonal.key_scale");
    const Real strength = pool.value<Real>("tonal.key_strength");

    std::ostringstream json;
    json << std::fixed << std::setprecision(6)
         << "{\"key\":\"" << jsonEscape(key)
         << "\",\"scale\":\"" << jsonEscape(scale)
         << "\",\"strength\":" << strength
         << "}";

    cout << json.str() << endl;
    essentia::shutdown();
    return 0;
  } catch (const std::exception& exc) {
    cerr << exc.what() << endl;
    essentia::shutdown();
    return 1;
  }
}
