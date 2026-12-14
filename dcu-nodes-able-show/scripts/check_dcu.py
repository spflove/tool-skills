#!/usr/bin/env python3
"""
DCU 资源状态检查模块

功能：
- 提供 DCUResourceChecker 类用于检查节点 DCU 资源使用状态
- 支持本地节点和远程节点（通过 SSH）
- 提取每张卡的算力占用率和显存占用率
- 支持程序化调用和命令行直接执行
- 支持单节点和多节点批量检查
"""

import os
import subprocess
import sys
import re
import socket
import argparse
import json
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed


# ============================================================================
# DCU 资源检查器类
# ============================================================================
class DCUResourceChecker:
    """DCU 资源状态检查器
    
    用于检查指定节点的 DCU（海光加速卡）资源使用情况，包括：
    - 每张卡的显存占用率
    - 每张卡的算力占用率
    - 节点整体空闲状态判断
    """
    
    def __init__(self):
        """初始化 DCU 资源检查器"""
        self.current_node = self._get_current_node()
    
    # ============================================================================
    # 私有方法：获取当前节点名称
    # ============================================================================
    def _get_current_node(self):
        """获取当前主机名作为节点名称
        
        Returns:
            str: 当前节点名称
        """
        try:
            current_node = socket.gethostname()
            if not current_node:
                raise ValueError("无法获取当前节点名称")
            return current_node
        except Exception as e:
            print(f"[错误] 获取节点名称失败: {e}", file=sys.stderr)
            sys.exit(1)
    
    @staticmethod
    def _ssh_opts():
        """SSH 选项：快速失败（不挂起等密码），短超时"""
        return [
            '-o', 'BatchMode=yes',
            '-o', 'ConnectTimeout=5',
            '-o', 'StrictHostKeyChecking=no',
            '-o', 'UserKnownHostsFile=/dev/null',
            '-o', 'LogLevel=ERROR',
        ]

    def _ssh_run(self, node, remote_cmd, timeout=30):
        """SSH 到节点执行命令，失败时尝试 sshpass（如 SSHPASS 环境变量设置且 sshpass 可用）。
        
        Returns:
            subprocess.CompletedProcess 或 None（全部失败）
        """
        ssh_base = ['ssh'] + self._ssh_opts()
        try:
            result = subprocess.run(
                ssh_base + [node] + remote_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=timeout,
            )
            if result.returncode == 0:
                return result
        except Exception:
            pass

        # 尝试 sshpass（用用户登录密码试一次）
        sshpass_pwd = os.environ.get('SSHPASS', '').strip()
        if sshpass_pwd and shutil.which('sshpass'):
            try:
                result = subprocess.run(
                    ['sshpass', '-e', 'ssh'] + self._ssh_opts() + [node] + remote_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                    timeout=timeout,
                )
                if result.returncode == 0:
                    return result
            except Exception:
                pass
        return None

    # ============================================================================
    # 私有方法:检查命令是否存在
    # ============================================================================
    def _check_command_exists(self, node, is_local=True):
        """检查 hy-smi 命令是否存在
        
        Args:
            node: 节点名称
            is_local: 是否为本地节点
            
        Returns:
            bool: 命令是否存在
        """
        if is_local:
            result = subprocess.run(
                ['which', 'hy-smi'],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True
            )
            return result.returncode == 0
        else:
            result = self._ssh_run(node, ['which', 'hy-smi'], timeout=15)
            return result is not None and result.returncode == 0
    
    # ============================================================================
    # 私有方法：执行 hy-smi 命令
    # ============================================================================
    def _execute_hy_smi_command(self, node, command_args, is_local=True):
        """执行 hy-smi 命令并返回输出
        
        Args:
            node: 节点名称
            command_args: hy-smi 命令参数列表
            is_local: 是否为本地节点
            
        Returns:
            tuple: (success, output)
        """
        if is_local:
            try:
                result = subprocess.run(
                    ['hy-smi'] + command_args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                    timeout=30,
                )
                if result.returncode != 0:
                    return False, None
                return True, result.stdout
            except subprocess.TimeoutExpired:
                return False, None
            except Exception:
                return False, None
        else:
            result = self._ssh_run(node, ['hy-smi'] + command_args, timeout=30)
            if result is None:
                return False, None
            if result.returncode != 0:
                return False, None
            return True, result.stdout
    
    # ============================================================================
    # 私有方法：解析所有卡的算力占用率
    # ============================================================================
    def _parse_all_compute_usage(self, output):
        """从 hy-smi -u 输出中解析所有卡的算力占用率
        
        Args:
            output: hy-smi -u 命令输出
            
        Returns:
            dict: {卡号: 算力占用率}
        """
        compute_dict = {}
        # 改进正则表达式，使用更宽松的匹配
        pattern = r'HCU\[(\d+)\]\s*:.*?HCU use \(%\):\s*([0-9.]+)'
        
        for line in output.split('\n'):
            match = re.search(pattern, line)
            if match:
                card_id = int(match.group(1))
                usage = float(match.group(2))
                compute_dict[card_id] = usage
        
        return compute_dict
    
    # ============================================================================
    # 私有方法：解析所有卡的显存占用率
    # ============================================================================
    def _parse_all_memory_usage(self, output):
        """从 hy-smi --showmemuse 输出中解析所有卡的显存占用率
        
        Args:
            output: hy-smi --showmemuse 命令输出
            
        Returns:
            dict: {卡号: 显存占用率}
        """
        memory_dict = {}
        # 改进正则表达式，使用更宽松的匹配
        pattern = r'HCU\[(\d+)\]\s*:.*?HCU memory use \(%\):\s*(\d+)'
        
        for line in output.split('\n'):
            match = re.search(pattern, line)
            if match:
                card_id = int(match.group(1))
                usage = int(match.group(2))
                memory_dict[card_id] = usage
        
        return memory_dict
    
    # ============================================================================
    # 公共方法：检查单个节点的 DCU 资源状态（带重试机制）
    # ============================================================================
    def check_node(self, node=None, retry_count=2, quiet=False):
        """检查指定节点的 DCU 资源使用状态（带重试机制）
        
        Args:
            node: 要检查的节点名称，如果为 None 则检查当前节点
            retry_count: 重试次数，默认2次
            quiet: 静默模式，不输出警告信息
            
        Returns:
            dict: 包含以下键值的字典：
                - 'node': 节点名称
                - 'success': 是否成功获取数据
                - 'error': 错误信息（如果失败）
                - 'cards': 卡片列表 [{'card_id': 卡号, 'compute': 算力%, 'memory': 显存%, 'is_idle': 是否空闲}, ...]
                - 'total_cards': 卡片总数
                - 'idle_cards': 空闲卡片数量
                - 'busy_cards': 占用卡片数量
                - 'is_idle': 节点是否完全空闲
                - 'formatted_output': 格式化的字符串输出
        """
        last_result = None
        
        for attempt in range(1, retry_count + 1):
            result = self._check_node_once(node)
            last_result = result
            
            # 如果成功且获取到了有效的卡片数据，直接返回
            if result['success'] and result['cards']:
                return result
            
            # 如果不是最后一次尝试，等待后重试
            if attempt < retry_count:
                if not quiet:
                    print(f"[警告] {node} 第{attempt}次检查{'失败' if not result['success'] else '数据异常'}，将进行第{attempt + 1}次重试...", file=sys.stderr)
        
        # 所有重试都失败，返回最后一次结果
        return last_result
    
    # ============================================================================
    # 私有方法：执行单次节点检查
    # ============================================================================
    def _check_node_once(self, node=None, quiet=False):
        """执行单次节点 DCU 资源检查
        
        Args:
            node: 要检查的节点名称，如果为 None 则检查当前节点
            quiet: 静默模式，不输出警告信息
            
        Returns:
            dict: 检查结果字典
        """
        # 如果未指定节点，使用当前节点
        if node is None:
            node = self.current_node
        
        is_local = (node == self.current_node)
        
        # 检查 hy-smi 命令是否存在
        if not self._check_command_exists(node, is_local):
            error_msg = f"{node} [Unavailable] hy-smi command not found"
            return {
                'node': node,
                'success': False,
                'error': error_msg,
                'cards': {},
                'is_idle': False,
                'formatted_output': error_msg
            }
        
        # 执行 hy-smi -u 获取算力占用
        success, output_u = self._execute_hy_smi_command(node, ['-u'], is_local)
        if not success:
            error_msg = f"{node} [Unavailable] {'Connection failed' if not is_local else 'Command execution failed'}"
            return {
                'node': node,
                'success': False,
                'error': error_msg,
                'cards': {},
                'is_idle': False,
                'formatted_output': error_msg
            }
        
        # 解析所有卡的算力占用率
        compute_dict = self._parse_all_compute_usage(output_u)
        
        # 执行 hy-smi --showmemuse 获取显存占用
        success_mem, output_mem = self._execute_hy_smi_command(node, ['--showmemuse'], is_local)
        memory_dict = {}
        if success_mem:
            memory_dict = self._parse_all_memory_usage(output_mem)
            # 验证是否正确解析到显存数据
            if not memory_dict and compute_dict:
                if not quiet:
                    print(f"[Warning] {node} Memory usage parsing failed, but compute data is normal", file=sys.stderr)
        else:
            if not quiet:
                print(f"[Warning] {node} Cannot get memory data (--showmemuse command failed)", file=sys.stderr)
        
        # 构建卡片详细信息（列表格式）
        all_cards = sorted(set(list(compute_dict.keys()) + list(memory_dict.keys())))
        cards_list = []
        is_idle = True
        idle_count = 0
        busy_count = 0
        
        for card_id in all_cards:
            compute = compute_dict.get(card_id, 0.0)
            memory = memory_dict.get(card_id, 0)
            card_is_idle = (compute == 0.0 and memory == 0)
            
            card_info = {
                'card_id': card_id,
                'compute': compute,
                'memory': memory,
                'is_idle': card_is_idle
            }
            cards_list.append(card_info)
            
            if card_is_idle:
                idle_count += 1
            else:
                busy_count += 1
                is_idle = False
        
        # 生成格式化输出
        formatted_output = self._format_result(node, cards_list, is_idle)
        
        return {
            'node': node,
            'success': True,
            'error': None,
            'cards': cards_list,
            'total_cards': len(cards_list),
            'idle_cards': idle_count,
            'busy_cards': busy_count,
            'is_idle': is_idle,
            'formatted_output': formatted_output
        }
    
    # ============================================================================
    # 私有方法：格式化输出结果
    # ============================================================================
    def _format_result(self, node, cards_list, is_idle):
        """格式化输出节点的资源使用情况

        每张卡都列出一行（Idle / Busy: Memory X%, Compute Y%），即使全部空闲也展开 0..N-1。

        Args:
            node: 节点名称
            cards_list: 卡片列表 [{'card_id': 卡号, 'compute': 算力%, 'memory': 显存%, 'is_idle': 是否空闲}, ...]
            is_idle: 节点是否完全空闲（保留入参以兼容旧调用方，当前未直接使用）

        Returns:
            str: 格式化的结果字符串
        """
        if not cards_list:
            return f"{node} [No DCU cards detected]"

        # 即使整节点空闲也逐卡列出，避免折叠成一行后无法看到 0-7 各卡状态
        lines = [f"{node} | DCU Status ({len(cards_list)} cards):"]

        for card in cards_list:
            card_id = card['card_id']
            compute = card['compute']
            memory = card['memory']

            if card['is_idle']:
                status = "Idle"
            else:
                parts = []
                if memory > 0:
                    parts.append(f"Memory: {memory}%")
                if compute > 0:
                    parts.append(f"Compute: {compute}%")
                status = "Busy: " + ", ".join(parts)

            lines.append(f"  HCU[{card_id}] | {status}")

        return "\n".join(lines)
    
    # ============================================================================
    # 公共方法：获取可用卡片列表
    # ============================================================================
    def get_available_cards(self, result):
        """从检查结果中提取可用的卡片列表
        
        Args:
            result: check_node 返回的结果字典
            
        Returns:
            list: 可用卡片列表 [{'card_id': 卡号, 'compute': 算力%, 'memory': 显存%}, ...]
                  如果检查失败则返回空列表
        """
        if not result or not result.get('success'):
            return []
        
        return [card for card in result.get('cards', []) if card['is_idle']]
    
    # ============================================================================
    # 公共方法：获取占用卡片列表
    # ============================================================================
    def get_busy_cards(self, result):
        """从检查结果中提取占用的卡片列表
        
        Args:
            result: check_node 返回的结果字典
            
        Returns:
            list: 占用卡片列表 [{'card_id': 卡号, 'compute': 算力%, 'memory': 显存%}, ...]
                  如果检查失败则返回空列表
        """
        if not result or not result.get('success'):
            return []
        
        return [card for card in result.get('cards', []) if not card['is_idle']]
# ============================================================================
# 主函数：命令行入口
# ============================================================================
def main():
    """主函数：支持命令行直接执行，可指定单节点或多节点

    用法：
        python check_dcu.py                              # 检查当前节点
        python check_dcu.py --node <节点名/IP>           # 检查单个节点
        python check_dcu.py -n <节点名/IP>               # 简写形式
        python check_dcu.py --nodes <节点1,节点2,...>    # 检查多个节点
        python check_dcu.py -N <节点1,节点2,...>         # 简写形式
    """

    parser = argparse.ArgumentParser(
        description='DCU 资源状态检查工具',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python check_dcu.py                              # 检查当前节点
  python check_dcu.py --node node01                # 检查单个节点
  python check_dcu.py -n 192.168.1.100             # 检查指定IP节点
  python check_dcu.py --nodes node01,node02,node03 # 检查多个节点
  python check_dcu.py -N "10.16.1.28,10.16.1.25"   # 检查多个IP节点
        """
    )
    parser.add_argument(
        '-n', '--node',
        type=str,
        default=None,
        help='要检查的单个节点名称或IP地址'
    )

    parser.add_argument(
        '-N', '--nodes',
        type=str,
        default=None,
        help='要检查的多个节点名称或IP地址（逗号分隔）'
    )

    args = parser.parse_args()

    checker = DCUResourceChecker()

    # 确定要检查的节点列表
    nodes_to_check = []

    if args.nodes:
        # 多节点模式
        nodes_to_check = [n.strip() for n in args.nodes.split(',') if n.strip()]
        if not nodes_to_check:
            print("[错误] 节点列表为空", file=sys.stderr)
            sys.exit(1)
    elif args.node:
        # 单节点模式
        nodes_to_check = [args.node]
    else:
        # 默认检查当前节点
        nodes_to_check = [None]  # None 表示当前节点

    # 执行一次检查（单轮，不再多轮采样）
    results = []

    if len(nodes_to_check) == 1:
        # 单节点直接检查
        result = checker.check_node(node=nodes_to_check[0])
        results.append(result)
    else:
        # 多节点并行检查
        print(f"开始检查 {len(nodes_to_check)} 个节点...\n")

        with ThreadPoolExecutor(max_workers=5) as executor:
            future_to_node = {
                executor.submit(checker.check_node, node=node): node
                for node in nodes_to_check
            }

            for future in as_completed(future_to_node):
                node = future_to_node[future]
                try:
                    result = future.result()
                    results.append(result)
                except Exception as e:
                    print(f"[错误] 检查节点 {node} 时发生异常: {e}", file=sys.stderr)
                    results.append({
                        'node': node,
                        'success': False,
                        'error': f'异常: {str(e)}',
                        'cards': [],
                        'total_cards': 0,
                        'idle_cards': 0,
                        'busy_cards': 0,
                        'is_idle': False,
                        'formatted_output': f"{node} [异常: {str(e)}]"
                    })

    # 输出每个节点的结果
    for result in results:
        print(result['formatted_output'])
        print()

    # 多节点时打印汇总
    if len(results) > 1:
        total = len(results)
        success_count = sum(1 for r in results if r['success'])
        failed_count = total - success_count
        idle_count = sum(1 for r in results if r.get('is_idle', False))

        print(f"Summary: total={total} success={success_count} failed={failed_count} idle={idle_count}")

    # 如果有失败的节点，返回非零退出码
    failed_count = sum(1 for r in results if not r['success'])
    if failed_count > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
