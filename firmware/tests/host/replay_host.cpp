// AutoShield - replay_host: runs the C++ supervisor (firmware/shared/autoshield_supervisor.h)
// on a LAPTOP, reading a replay trace from stdin and printing telemetry and event JSON lines.
// tools/compare.py builds and runs it to prove the C++ port gives the same answers as the
// Python reference, without any board. Build by hand (any C++11 compiler):
//     c++ -O2 -std=c++11 -I firmware/shared firmware/tests/host/replay_host.cpp -o replay_host
//
// Trace lines (tools/replay.py writes them):
//     F,<t_us>,<id hex>,<dlc>,<data hex>   a CAN frame (contract replay line)
//     R,<t_us>,<gz_cdps>                   a reference-IMU sample
//     B,<t_us>,<duration_ms>               the gateway started a test burst
//     D,<t_us>                             a firmware deployment started (boot grace)
//     A,<t_us>,<0|1>                       auto-recovery off/on
//     # ...                                comment
// A step (every CFG_STEP_S) runs as soon as a line at or after its end time is read, so every
// frame before the step's end is already in. Steps after the last line are not run.
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "autoshield_supervisor.h"

static AsSupervisor sup;   // large: static, never on the stack

static void print_json_string(const char* s) {
  putchar('"');
  for (; *s; s++) {
    if (*s == '"' || *s == '\\') putchar('\\');
    putchar(*s);
  }
  putchar('"');
}

static void print_step(const AsStep& s) {
  printf("{\"type\":\"telemetry\",\"v\":1,\"t_ms\":%" PRId64 ",\"features\":[", as_us_to_ms_rounded(s.t_us));
  for (int i = 0; i < MODEL_N_FEATURES; i++) printf("%s%.9g", i ? "," : "", s.features[i]);
  printf("],\"bus\":{\"fps\":%.9g,\"load_pct\":%.9g},", s.fps, s.load_pct);
  printf("\"ml\":{\"anomaly_score\":%.9g,\"anomaly\":%s},", s.anomaly_score, s.anomaly_raw ? "true" : "false");
  printf("\"monitors\":{\"hb_age_ms\":%.9g,\"flood\":%s,\"drift_ewma\":%.9g,\"drift_state\":\"%s\"},",
         s.hb_age_ms, s.flood ? "true" : "false", s.drift_ewma, s.drift_state);
  printf("\"sensor\":{\"trust\":%.9g},", s.trust);
  printf("\"context\":{\"test_burst\":%s},", s.test_burst ? "true" : "false");
  printf("\"nodes\":[{\"isolated\":%s}],", s.isolated ? "true" : "false");
  printf("\"severity\":\"%s\",\"action\":", s.severity);
  if (s.action) print_json_string(s.action); else printf("null");
  printf("}\n");
  for (int k = 0; k < s.n_events; k++) {
    const AsEvent& e = s.events[k];
    printf("{\"type\":\"event\",\"v\":1,\"t_ms\":%" PRId64 ",\"kind\":\"%s\",\"severity\":\"%s\",\"detail\":",
           e.t_ms, e.kind, e.severity);
    print_json_string(e.detail);
    printf("}\n");
  }
}

static int hexval(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

int main() {
  static AsStep out;
  const int64_t step_us = as_s_to_us(CFG_STEP_S);
  int64_t next_end = step_us;
  char line[512];
  long lineno = 0;
  while (fgets(line, sizeof line, stdin)) {
    lineno++;
    char* p = line;
    while (*p == ' ' || *p == '\t') p++;
    if (*p == '#' || *p == '\n' || *p == '\r' || *p == '\0') continue;
    char kind = *p;
    if (p[1] != ',') { fprintf(stderr, "line %ld: bad line\n", lineno); return 2; }
    char* q = p + 2;
    int64_t t = strtoll(q, &q, 10);
    while (next_end <= t) {           // every frame before next_end has been read
      sup.step(next_end, &out);
      print_step(out);
      next_end += step_us;
    }
    if (kind == 'F') {
      if (*q != ',') { fprintf(stderr, "line %ld: bad F line\n", lineno); return 2; }
      unsigned long id = strtoul(q + 1, &q, 16);
      int dlc = (int)strtol(q + 1, &q, 10);
      uint8_t data[8] = {0};
      int nbytes = 0;
      if (*q == ',') {
        q++;
        while (nbytes < 8 && hexval(q[0]) >= 0 && hexval(q[1]) >= 0) {
          data[nbytes++] = (uint8_t)(hexval(q[0]) * 16 + hexval(q[1]));
          q += 2;
        }
      }
      sup.addFrame(t, (uint16_t)id, (uint8_t)dlc, nbytes >= 8 ? data : NULL);
    } else if (kind == 'R') {
      sup.addRef(t, strtof(q + 1, NULL));
    } else if (kind == 'B') {
      sup.startTestBurst(t, (uint32_t)strtoul(q + 1, NULL, 10));
    } else if (kind == 'D') {
      sup.startDeploy(t);
    } else if (kind == 'A') {
      sup.setAutoRecovery(strtol(q + 1, NULL, 10) != 0);
    } else {
      fprintf(stderr, "line %ld: unknown line type '%c'\n", lineno, kind);
      return 2;
    }
  }
  fflush(stdout);
  return 0;
}
