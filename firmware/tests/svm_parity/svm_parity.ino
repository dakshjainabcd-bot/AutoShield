// AutoShield - svm_parity (roadmap step 5.3)
// Runs the One-Class SVM decision function on the ESP32 with single-precision floats and
// checks it against the values Python computed (model_test_vectors.h).
// Board: ESP32S3 Dev Module (the gateway). Also runs on an ESP32 Dev Module.
// Serial Monitor: 115200 baud. No wiring needed.
//
// The three .h files in this folder are GENERATED. Do not edit them. After retraining the
// model or changing core/config.json, run from the repository root:
//     python tools/export_header.py
//
// Check on your machine: this sketch was generated without an ESP32 compiler; compile it,
// upload it, and record the printed result (PASS/FAIL, max difference, inference time).

#include <math.h>
#include "model_params.h"
#include "config.h"
#include "model_test_vectors.h"

// The same formula as core/model.py: returns f(x). anomaly_score = -f(x).
float svm_decision(const float x_raw[MODEL_N_FEATURES]) {
  float xs[MODEL_N_FEATURES];
  for (int i = 0; i < MODEL_N_FEATURES; i++) xs[i] = (x_raw[i] - MODEL_MEAN[i]) / MODEL_SCALE[i];
  float sum = 0.0f;
  for (int k = 0; k < MODEL_N_SV; k++) {
    float d2 = 0.0f;
    for (int i = 0; i < MODEL_N_FEATURES; i++) {
      float d = MODEL_SV[k][i] - xs[i];
      d2 += d * d;
    }
    sum += MODEL_DUAL[k] * expf(-MODEL_GAMMA * d2);
  }
  return sum + MODEL_INTERCEPT;
}

void setup() {
  Serial.begin(115200);
  delay(2000);
  Serial.println("=== AutoShield svm_parity ===");
  Serial.printf("Model %s (sha %s), %d support vectors, %d test vectors\n",
                MODEL_VERSION, MODEL_SOURCE_SHA256, MODEL_N_SV, TV_COUNT);
  if (strcmp(MODEL_SOURCE_SHA256, TV_MODEL_SHA256) != 0) {
    Serial.println("FAIL: test vectors were made for a different model. Re-run export_header.py");
    return;
  }

  float maxDiff = 0.0f;
  int worst = -1, verdictMismatch = 0;
  for (int n = 0; n < TV_COUNT; n++) {
    float f = svm_decision(TV_X[n]);
    float diff = fabsf(f - TV_EXPECTED[n]);
    if (diff > maxDiff) { maxDiff = diff; worst = n; }
    bool anomalyHere = (-f) > MODEL_THRESHOLD;
    bool anomalyPy = (-TV_EXPECTED[n]) > MODEL_THRESHOLD;
    if (anomalyHere != anomalyPy) verdictMismatch++;
  }

  // Timing: average of 100 inferences on the first vector.
  volatile float sink = 0.0f;
  uint32_t t0 = micros();
  for (int r = 0; r < 100; r++) sink += svm_decision(TV_X[0]);
  uint32_t perInferenceUs = (micros() - t0) / 100;

  Serial.printf("Max |f_esp32 - f_python| = %.6g at vector %d (tolerance %.6g)\n",
                maxDiff, worst, TV_TOLERANCE);
  Serial.printf("Anomaly verdict mismatches: %d of %d\n", verdictMismatch, TV_COUNT);
  Serial.printf("One inference: %lu us | free heap: %u bytes\n",
                (unsigned long)perInferenceUs, ESP.getFreeHeap());
  Serial.printf("Config check: hb deadline %ld ms, window %.3f s, step %.3f s\n",
                (long)CFG_HB_DEADLINE_MS, CFG_WINDOW_S, CFG_STEP_S);
  Serial.println((maxDiff <= TV_TOLERANCE && verdictMismatch == 0) ? "RESULT: PASS" : "RESULT: FAIL");
}

void loop() {
  delay(10000);
}
