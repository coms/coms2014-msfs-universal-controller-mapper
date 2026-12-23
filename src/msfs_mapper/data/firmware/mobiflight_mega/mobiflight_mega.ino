#include <Arduino.h>
#include "mobiflight_config.h"
const unsigned long DEBOUNCE_MS = 25;

struct ButtonState {
  bool stable;
  bool reading;
  unsigned long changedAt;
};

ButtonState buttons[BUTTON_COUNT];
ButtonState pushes[ENCODER_COUNT];  // a knob's own push button, if it has one
volatile int8_t encoderSteps[ENCODER_COUNT] = {};
volatile int8_t encoderDetents[ENCODER_COUNT] = {};
volatile uint8_t encoderPrevious[ENCODER_COUNT] = {};
const int8_t QUADRATURE[16] = {0, -1, 1, 0, 1, 0, 0, -1, -1, 0, 0, 1, 0, 1, -1, 0};

void updateEncoder(uint8_t index) {
  uint8_t state = (digitalRead(encoderPins[index][0]) << 1) |
                  digitalRead(encoderPins[index][1]);
  uint8_t transition = (encoderPrevious[index] << 2) | state;
  encoderPrevious[index] = state;
  int8_t step = QUADRATURE[transition];
  if (step != 0) {
    int8_t next = encoderSteps[index] + step;
    if (next >= 4) {
      encoderSteps[index] = 0;
      if (encoderDetents[index] < 8) ++encoderDetents[index];
    } else if (next <= -4) {
      encoderSteps[index] = 0;
      if (encoderDetents[index] > -8) --encoderDetents[index];
    } else {
      encoderSteps[index] = next;
    }
  }
}

void encoder0Changed() { updateEncoder(0); }
void encoder1Changed() { updateEncoder(1); }
void encoder2Changed() { updateEncoder(2); }

void setup() {
  Serial.begin(115200);
  for (uint8_t i = 0; i < BUTTON_COUNT; ++i) {
    pinMode(buttonPins[i], INPUT_PULLUP);
    buttons[i] = {digitalRead(buttonPins[i]) == LOW,
                  digitalRead(buttonPins[i]) == LOW, millis()};
  }
  uint8_t pushMask = 0;
  for (uint8_t i = 0; i < ENCODER_COUNT; ++i) {
    if (encoderPushPins[i] != NO_PIN) {
      pinMode(encoderPushPins[i], INPUT_PULLUP);
      bool down = digitalRead(encoderPushPins[i]) == LOW;
      pushes[i] = {down, down, millis()};
      pushMask |= 1 << i;
    }
    pinMode(encoderPins[i][0], INPUT_PULLUP);
    pinMode(encoderPins[i][1], INPUT_PULLUP);
    encoderPrevious[i] = (digitalRead(encoderPins[i][0]) << 1) |
                         digitalRead(encoderPins[i][1]);
  }
  if (ENCODER_COUNT > 0) {
    attachInterrupt(digitalPinToInterrupt(encoderPins[0][0]), encoder0Changed, CHANGE);
    attachInterrupt(digitalPinToInterrupt(encoderPins[0][1]), encoder0Changed, CHANGE);
  }
  if (ENCODER_COUNT > 1) {
    attachInterrupt(digitalPinToInterrupt(encoderPins[1][0]), encoder1Changed, CHANGE);
    attachInterrupt(digitalPinToInterrupt(encoderPins[1][1]), encoder1Changed, CHANGE);
  }
  if (ENCODER_COUNT > 2) {
    attachInterrupt(digitalPinToInterrupt(encoderPins[2][0]), encoder2Changed, CHANGE);
    attachInterrupt(digitalPinToInterrupt(encoderPins[2][1]), encoder2Changed, CHANGE);
  }
  // Protocol 2: buttons, encoders, and a bit per encoder that can be pressed.
  Serial.print("READY,2,");
  Serial.print(BUTTON_COUNT);
  Serial.print(",");
  Serial.print(ENCODER_COUNT);
  Serial.print(",");
  Serial.println(pushMask);
}

// Debounce one pin; true when its settled state changed.
bool debounced(uint8_t pin, ButtonState &state, unsigned long now) {
  bool reading = digitalRead(pin) == LOW;
  if (reading != state.reading) {
    state.reading = reading;
    state.changedAt = now;
  }
  if (reading != state.stable && now - state.changedAt >= DEBOUNCE_MS) {
    state.stable = reading;
    return true;
  }
  return false;
}

void loop() {
  unsigned long now = millis();
  for (uint8_t i = 0; i < BUTTON_COUNT; ++i) {
    if (debounced(buttonPins[i], buttons[i], now)) {
      Serial.print("B,");
      Serial.print(i);
      Serial.print(",");
      Serial.println(buttons[i].stable ? 1 : 0);
    }
  }
  for (uint8_t i = 0; i < ENCODER_COUNT; ++i) {
    if (encoderPushPins[i] != NO_PIN && debounced(encoderPushPins[i], pushes[i], now)) {
      Serial.print("P,");
      Serial.print(i);
      Serial.print(",");
      Serial.println(pushes[i].stable ? 1 : 0);
    }
    noInterrupts();
    int8_t pending = encoderDetents[i];
    encoderDetents[i] = 0;
    interrupts();
    while (pending > 0) {
      Serial.print("E,");
      Serial.print(i);
      Serial.println(",1");
      --pending;
    }
    while (pending < 0) {
      Serial.print("E,");
      Serial.print(i);
      Serial.println(",-1");
      ++pending;
    }
  }
}
