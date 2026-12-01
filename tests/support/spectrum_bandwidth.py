"""装配测试共用的带宽状态与预期命令。"""

SPECTRUM_IDENTITY = "Ceyear Technologies,4082F,TEST,1.12.04"
BANDWIDTH_OPERATIONS = [
    ("query", "BAND:RES?"), ("query", "BAND:VID?"),
    ("query", "BAND:RES:AUTO?"), ("query", "BAND:VID:AUTO?"),
    ("write", "BAND:RES:AUTO OFF"), ("write", "BAND:VID:AUTO OFF"),
    ("write", "BAND:RES 1e+06"), ("write", "BAND:VID 300000"),
    ("query", "BAND:RES?"), ("query", "BAND:VID?"),
    ("query", "BAND:RES:AUTO?"), ("query", "BAND:VID:AUTO?"),
]


class BandwidthState:
    def __init__(self):
        self.hz = {"BAND:RES": 3e6, "BAND:VID": 1e6}
        self.auto = {f"{key}:AUTO": True for key in self.hz}

    def write(self, command):
        key, _, value = command.partition(" ")
        if key in self.hz:
            self.hz[key] = float(value)
        if key in self.auto:
            self.auto[key] = {"ON": True, "OFF": False}[value]
        if key == "FREQ:SPAN":
            for bandwidth in self.hz:
                if self.auto[f"{bandwidth}:AUTO"]:
                    self.hz[bandwidth] = 100e3

    def query(self, command):
        key = command.removesuffix("?")
        if key in self.hz:
            return repr(self.hz[key])
        if key in self.auto:
            return str(int(self.auto[key]))
        return None
