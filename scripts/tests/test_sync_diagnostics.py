import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

source = Path(__file__).resolve().parents[1] / 'collect-sync-diagnostics.py'
spec = importlib.util.spec_from_file_location('diag', source)
diag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diag)


class Tests(unittest.TestCase):
    def raw(self, second=False):
        fields = ['0']*24
        fields[0] = 'S'
        fields[11], fields[12], fields[19] = ('600' if second else '100'), '50', '90000'
        cpu = '1100 0 1100 8350 50 0 0 0' if second else '1000 0 1000 8000 0 0 0 0'
        disk = '11 0 102 101 21 0 204 402 0 1000 2000' if second else '1 0 2 1 1 0 4 2 0 0 0'
        net = '6000 2 0 5 0 0 0 0 12000 2 0 0 0 0 0 0' if second else '1000 1 0 0 0 0 0 0 2000 1 0 0 0 0 0 0'
        return {'/proc/stat':'cpu '+cpu+'\n', '/proc/diskstats':'8 0 vda '+disk+'\n',
                '/proc/net/dev':' eth0: '+net+'\n', '/proc/123/stat':'123 (nitro name) '+' '.join(fields)}

    def test_resource_rates_and_container_events(self):
        args = SimpleNamespace(pid=None, container='node-nitro-1', timeout=1, disk_path=['/'])
        def cgroup(second):
            return {'v2':{'path':'/sys/fs/cgroup/docker/test', 'files':{
                'cpu.stat': 'nr_throttled '+('7' if second else '2')+'\n',
                'memory.events': 'oom_kill '+('1' if second else '0')+'\n'}}}
        previous = {}
        state = {'state':{'pid':123,'running':True,'id':'test'}}
        with patch.object(diag, 'host_snapshot', side_effect=[self.raw(),self.raw(True)]), \
             patch.object(diag, 'docker_state', return_value=state), \
             patch.object(diag, 'container_processes', return_value={}), \
             patch.object(diag, 'cgroup_snapshot', side_effect=[cgroup(False),cgroup(True)]), \
             patch.object(diag.time, 'monotonic', side_effect=[100,105]), \
             patch.object(diag.os, 'sysconf', return_value=100):
            first = diag.hardware_snapshot(args, previous)
            second = diag.hardware_snapshot(args, previous)
        self.assertNotIn('cpu_percent', first)
        self.assertAlmostEqual(second['cpu_percent']['busy'],100/3)
        self.assertAlmostEqual(second['cpu_percent']['iowait'],100/12)
        self.assertEqual(second['disk_rates']['vda']['read_await_ms'],10)
        self.assertEqual(second['disk_rates']['vda']['write_await_ms'],20)
        self.assertEqual(second['disk_rates']['vda']['io_busy_percent'],20)
        self.assertEqual(second['disk_rates']['vda']['average_queue'],0.4)
        self.assertEqual(second['network_rates']['eth0']['rx_bytes_sec'],1000)
        self.assertEqual(second['network_rates']['eth0']['tx_bytes_sec'],2000)
        self.assertEqual(second['network_rates']['eth0']['rx_drops_delta'],5)
        self.assertEqual(second['process_cpu_percent_one_core'],100)
        self.assertEqual(second['cgroup_counter_deltas']['/sys/fs/cgroup/docker/test/cpu.stat:nr_throttled'],5)
        self.assertEqual(second['cgroup_counter_deltas']['/sys/fs/cgroup/docker/test/memory.events:oom_kill'],1)

    def test_split_container_processes(self):
        body=b'PID PPID COMMAND\n123 1 splitter\n456 123 nitro\n789 123 execution\n'
        def read(path,*a,**k):
            return 'raw:'+str(path)
        with patch.object(diag,'command_output',return_value={'result':body}), \
             patch.object(Path,'read_text',read), \
             patch.object(Path,'iterdir',return_value=iter([])):
            value=diag.container_processes('node-nitro-1',1)
        self.assertEqual(set(value['processes']),{'123','456','789'})
        self.assertEqual(value['processes']['789']['name'],'execution')
        self.assertEqual(value['processes']['789']['raw']['io'],'raw:/proc/789/io')

    def test_v2_cgroup_files(self):
        mapping = {'/proc/123/cgroup':'0::/docker/test\n', '/proc/mounts':'none /sys/fs/cgroup cgroup2 rw 0 0\n',
                   '/sys/fs/cgroup/docker/test/cpu.stat':'nr_throttled 7\n',
                   '/sys/fs/cgroup/docker/test/memory.events':'oom_kill 1\n'}
        with patch.object(Path,'read_text',lambda p,*a,**k:mapping[str(p)]), \
             patch.object(Path,'is_file',lambda p:str(p) in mapping):
            data = diag.cgroup_snapshot(123)
        self.assertEqual(data['v2']['files']['memory.events'],'oom_kill 1\n')

    def test_v1_cgroup_files(self):
        mapping = {'/proc/123/cgroup':'1:cpu,cpuacct:/docker/test\n2:memory:/docker/test\n',
                   '/proc/mounts':'none /sys/fs/cgroup/cpu,cpuacct cgroup rw,cpu,cpuacct 0 0\nnone /sys/fs/cgroup/memory cgroup rw,memory 0 0\n',
                   '/sys/fs/cgroup/cpu,cpuacct/docker/test/cpu.stat':'nr_throttled 7\n',
                   '/sys/fs/cgroup/memory/docker/test/memory.limit_in_bytes':'1073741824\n'}
        with patch.object(Path,'read_text',lambda p,*a,**k:mapping[str(p)]), \
             patch.object(Path,'is_file',lambda p:str(p) in mapping):
            data = diag.cgroup_snapshot(123)
        self.assertEqual(data['memory']['files']['memory.limit_in_bytes'],'1073741824\n')

    def test_profiles_refresh_pid_without_executing_shell(self):
        args = SimpleNamespace(pprof='http://127.0.0.1:6071',pprof_netns=True,container='node-nitro-1',timeout=1)
        states = [{'state':{'running':True,'pid':123,'id':'a'}}, {'state':{'running':True,'pid':456,'id':'b'}}]
        with patch.object(diag,'docker_state',side_effect=states), \
             patch.object(diag,'command_output',side_effect=lambda *a,**k:{'result':b'goroutine fixture'}) as command:
            first = diag.profile_request(args,'goroutine?debug=2',1)
            second = diag.profile_request(args,'goroutine?debug=2',1)
        self.assertEqual(first['container_pid'],123)
        self.assertEqual(second['container_pid'],456)
        self.assertIn('456',command.call_args.args[0])
        self.assertEqual(command.call_args.args[0][:4],['nsenter','--target','456','--net'])
        self.assertEqual(command.call_args.args[0][-1],'http://127.0.0.1:6071/debug/pprof/goroutine?debug=2')

    def test_command_timeout_and_stderr_logs(self):
        import sys
        value = diag.command_output([sys.executable,'-c','import time; time.sleep(3)'],0.05)
        self.assertEqual(value['error'],'TimeoutExpired')
        value = diag.command_output([sys.executable,'-c','import sys; print("stdout"); print("node-log",file=sys.stderr)'],2,merge_stderr=True)
        self.assertIn(b'node-log',value['result'])
        self.assertIn(b'stdout',value['result'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
