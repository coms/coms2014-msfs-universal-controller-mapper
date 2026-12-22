"""A serial port with MobiFlight firmware behind it, following its CmdMessenger source."""


class FakeBoard:
    CONFIG = "8.2.3.1.ENC1:8.18.19.1.ENC2:8.20.21.1.HDG knob:1.22.BTN1:1.23.BTN2:3.13.Lamp:18.54.5.Pot:"

    def __init__(self, name="Radio box", serial="SN-ABC-123", config=CONFIG, boot_reads=2):
        self.name, self.serial, self.config = name, serial, config
        self.out = bytearray()
        self.boot_reads = boot_reads  # opening the port restarts the board: early questions are lost
        self.ready = False
        self.closed = False
        self.asked = []

    def write(self, data):
        self.asked.append(data)
        if self.boot_reads > 0:
            return
        if data == b"9;":
            self.say(f"10,MobiFlight Mega,{self.name},{self.serial},2.5.1,1.2;")
        elif data == b"12;":
            self.ready = True
            self.say(f"10,{self.config};")

    def read(self, _size):
        self.boot_reads -= 1
        chunk, self.out = bytes(self.out[:7]), self.out[7:]  # commands arrive in pieces
        return chunk

    def say(self, text):
        self.out += text.encode("ascii") + b"\r\n"

    def turn(self, name, right, fast=False):
        self.say(f"6,{name},{(2 if right else 0) + fast};")

    def push(self, name):
        self.say(f"7,{name},0;")
        self.say(f"7,{name},1;")

    def close(self):
        self.closed = True
