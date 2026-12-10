
import ctypes

SUCCESS = 0
NOT_SUPPORTED = 3
INSUFFICIENT_SIZE = 7
NO_PERMISSION = 4
UNAVAILABLE = 0xFFFFFFFF


class Utilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class Memory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


class Process(ctypes.Structure):
    _fields_ = [("pid", ctypes.c_uint), ("usedGpuMemory", ctypes.c_ulonglong),
                ("gpuInstanceId", ctypes.c_uint), ("computeInstanceId", ctypes.c_uint)]


class Nvml:
    def __init__(self):
        self.library = ctypes.CDLL("libnvidia-ml.so.1")
        self.handle = ctypes.c_void_p()
        self.initialized = False
        self.devices = []
        self.library.nvmlInit_v2.restype = ctypes.c_int
        self.library.nvmlShutdown.restype = ctypes.c_int
        self._call(self.library.nvmlInit_v2)
        self.initialized = True
        count = ctypes.c_uint()
        get_count = getattr(self.library, "nvmlDeviceGetCount_v2", self.library.nvmlDeviceGetCount)
        get_count.argtypes = (ctypes.POINTER(ctypes.c_uint),)
        get_count.restype = ctypes.c_int
        self._call(get_count, ctypes.byref(count))
        get_device = getattr(self.library, "nvmlDeviceGetHandleByIndex_v2",
                             self.library.nvmlDeviceGetHandleByIndex)
        get_device.argtypes = (ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))
        get_device.restype = ctypes.c_int
        for index in range(count.value):
            device = ctypes.c_void_p()
            self._call(get_device, index, ctypes.byref(device))
            self.devices.append(device)

    def _call(self, function, *args):
        result = function(*args)
        if result != SUCCESS:
            message = f"NVML 调用 {function.__name__} 返回 {result}"
            if result == NO_PERMISSION:
                raise PermissionError(message)
            if result in {NOT_SUPPORTED, INSUFFICIENT_SIZE}:
                raise RuntimeError(message)
            raise OSError(message)
        return result

    def _optional(self, function, *args):
        result = function(*args)
        return result == SUCCESS

    def _name(self, device):
        buffer = ctypes.create_string_buffer(96)
        function = self.library.nvmlDeviceGetName
        function.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint)
        function.restype = ctypes.c_int
        if function(device, buffer, len(buffer)) == SUCCESS:
            return buffer.value.decode("utf-8", "replace")
        return "NVIDIA"

    def _processes(self, device, kind):
        function = getattr(self.library, f"nvmlDeviceGet{kind}RunningProcesses_v3", None)
        if function is None:
            function = getattr(self.library, f"nvmlDeviceGet{kind}RunningProcesses_v2", None)
        if function is None:
            function = getattr(self.library, f"nvmlDeviceGet{kind}RunningProcesses", None)
        function.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint),
                             ctypes.POINTER(Process))
        function.restype = ctypes.c_int
        count = ctypes.c_uint()
        result = function(device, ctypes.byref(count), None)
        if result == SUCCESS:
            return []
        if result != INSUFFICIENT_SIZE or count.value > 16384:
            if result in {NOT_SUPPORTED, 2, 6}:
                return []
            raise OSError(f"NVML 进程调用返回 {result}")
        processes = (Process * count.value)()
        self._call(function, device, ctypes.byref(count), processes)
        return list(processes[:count.value])

    def snapshot(self):
        gpus = []
        processes = {}
        for index, device in enumerate(self.devices):
            util, memory = Utilization(), Memory()
            get_util = self.library.nvmlDeviceGetUtilizationRates
            get_util.argtypes = (ctypes.c_void_p, ctypes.POINTER(Utilization))
            get_util.restype = ctypes.c_int
            utilization = None
            if get_util(device, ctypes.byref(util)) == SUCCESS and util.gpu != UNAVAILABLE:
                utilization = util.gpu

            get_memory = self.library.nvmlDeviceGetMemoryInfo
            get_memory.argtypes = (ctypes.c_void_p, ctypes.POINTER(Memory))
            get_memory.restype = ctypes.c_int
            memory_used = memory_total = None
            if get_memory(device, ctypes.byref(memory)) == SUCCESS:
                memory_total = memory.total
                memory_used = memory.used if memory.used != 0xFFFFFFFFFFFFFFFF else None

            temperature = ctypes.c_uint()
            get_temperature = self.library.nvmlDeviceGetTemperature
            get_temperature.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint))
            get_temperature.restype = ctypes.c_int
            temp = None
            if get_temperature(device, 0, ctypes.byref(temperature)) == SUCCESS:
                temp = temperature.value

            power_mw = ctypes.c_uint()
            get_power = self.library.nvmlDeviceGetPowerUsage
            get_power.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint))
            get_power.restype = ctypes.c_int
            power = None
            if get_power(device, ctypes.byref(power_mw)) == SUCCESS:
                power = round(power_mw.value / 1000, 1)

            gpus.append({"index": index, "name": self._name(device), "utilization": utilization,
                         "memoryUsedBytes": memory_used, "memoryTotalBytes": memory_total,
                         "temperatureC": temp, "powerWatts": power})
            for kind in ("Compute", "Graphics"):
                for process in self._processes(device, kind):
                    key = (index, process.pid)
                    size = None if process.usedGpuMemory == 0xFFFFFFFFFFFFFFFF else process.usedGpuMemory
                    prior = processes.get(key)
                    if prior is None or (size is not None and (prior["memoryBytes"] is None or size > prior["memoryBytes"])):
                        processes[key] = {"index": index, "pid": process.pid, "smPct": None,
                                          "memoryBytes": size}
        if not gpus:
            raise RuntimeError("NVML 未返回 GPU 设备")
        return gpus, list(processes.values())

    def close(self):
        if self.initialized:
            self.initialized = False
            self.library.nvmlShutdown()
            self.devices = []
