"""QML 页面装载用的最小表单桩：只提供组件读取的属性，不做业务逻辑。"""


class WelcomeFormStub:
    background = ""


class DiscoveryFormStub:
    state = {
        "subnet": "192.168.1.0/24", "mode": 0, "ready": True, "scanning": False,
        "hasResults": False, "editable": True, "selectable": False,
        "selected": False, "allSelected": False, "status": "", "hint": "",
        "error": "",
    }
    modes = ["网络设备扫描", "模拟设备（离线演示）"]

    def editSubnet(self, text):
        pass

    def chooseMode(self, index):
        pass

    def select(self, key, checked):
        pass

    def request(self, action):
        pass

    def __len__(self):
        return 0

    def rowCount(self, parent=None):
        return 0

    def data(self, index, role):
        return None


class RackFormStub:
    state = {
        "selected": "", "driver": False, "editable": True,
        "slots": [""] * 9, "source": "", "analyzer": "", "placed": 0, "total": 0,
        "ready": False,
    }
    tray = []

    def select(self, supply):
        pass

    def placeSelected(self, index):
        pass

    def place(self, supply, index):
        pass

    def request(self, action):
        pass


class PowerFormStub:
    state = {"readOnly": "", "error": "", "back": True,
             "backText": "上一步", "navigable": True}
    supplies = []
    devices = {}

    def request(self, action):
        pass


class TestFormStub:
    state = {
        "readOnly": "", "simulation": "", "driver": False, "editable": True,
        "back": True, "status": "", "error": "", "finalize": False,
        "finalizeText": "连接仪器", "finalizeTip": "", "connecting": False,
        "cleanupRequired": False, "returnToMeasurement": False,
        "compression": 0, "attenuator": 0,
    }
    fields = {}
    invalid = {}
    choices = {"compression": ["5dB"], "attenuator": ["30dB"]}
    previews = {
        "frequency": "", "frequencySummary": "", "frequencyDetail": "",
        "frequencyWarning": False, "rebuild": False, "scan": [],
        "scanWarning": [], "scanTips": [], "scanSummary": "",
        "summaryWarning": False, "scanDetail": "",
    }
    scanCount = 1

    def edit(self, key, value):
        pass

    def choose(self, key, index):
        pass

    def scanAction(self, action, index):
        pass

    def request(self, action):
        pass
