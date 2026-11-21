"""Exercise Agent -> stdio MCP -> independent application -> real MongoDB."""
import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid

import yaml
from mcp import ClientSession,StdioServerParameters
from mcp.client.stdio import stdio_client
from app_runtime import load_config,status


class ApplicationIntegrationTests(unittest.TestCase):
    def test_bootstrap_shared_app_mcp_contract_and_real_write_read_delete(self):
        root=Path(__file__).resolve().parents[1]
        original={k:v for k,v in load_config().items() if not k.startswith('_')}
        with tempfile.TemporaryDirectory() as temp:
            directory=Path(temp)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
            config=original
            config['storage']['backend']='mongodb'
            name='memory_rag_app_test_'+uuid.uuid4().hex
            config['storage']['mongodb']['database']=name
            config['application'].update(port=port,runtime_dir=str(directory/'app'),visible_console=False,preload_model=False)
            for k,v in list(config['paths'].items()):config['paths'][k]=str(directory/'data'/Path(v).name)
            config['paths']['ai_memory_dir']=str(directory);config['paths']['data_dir']=str(directory/'data')
            path=directory/'settings.yaml';path.write_text(yaml.safe_dump(config,allow_unicode=True),encoding='utf8')
            loaded=load_config(path)
            params=StdioServerParameters(command=sys.executable,args=['-u',str(root/'mcp/server.py')],cwd=str(directory),
                env={**os.environ,'MEMORY_RAG_CONFIG':str(path),'PYTHONIOENCODING':'utf-8'})
            try:
                async def exercise():
                    async with stdio_client(params) as (read,write):
                        async with ClientSession(read,write,read_timeout_seconds=timedelta(seconds=240)) as session:
                            initialized = await session.initialize()
                            self.assertEqual(initialized.serverInfo.name, config["server"]["name"])
                            tools=(await session.list_tools()).tools
                            self.assertEqual({t.name for t in tools},{'save_fact','save_chatEvent','create_project','save_project','update','search','get_details_by_ids','delete_by_ids'})
                            pid=status(loaded)['pid']
                            async with stdio_client(params) as (r2,w2):
                                async with ClientSession(r2,w2,read_timeout_seconds=timedelta(seconds=240)) as other:
                                    await other.initialize();await other.list_tools()
                                    self.assertEqual(status(loaded)['pid'],pid)
                            self.assertEqual(status(loaded)['pid'],pid)
                            saved=await session.call_tool('save_fact',{'title':'应用集成测试事实','short_summary':'真实 MCP 读写验证',
                                'detailed_summary':'这是临时集成测试数据，应在测试结束时删除。'})
                            self.assertFalse(saved.isError, saved.content)
                            value=saved.structuredContent;record_id=value['id']
                            detail=await session.call_tool('get_details_by_ids',{'ids':[record_id]})
                            self.assertFalse(detail.isError,detail.content)
                            self.assertEqual(detail.structuredContent['records'][0]['title'],'应用集成测试事实')
                            deadline=time.monotonic()+120
                            rebuild=directory/'data/rebuild_state.json'
                            while rebuild.exists() and json.loads(rebuild.read_text(encoding='utf8')).get('state')=='running':
                                if time.monotonic()>deadline:raise TimeoutError('Initial index did not become ready')
                                await asyncio.sleep(.1)
                            chat=await session.call_tool('save_chatEvent',{'title':'临时会话','short_summary':'结构化消息读写',
                                'raw_dialogue':{'schema_version':1,'metadata':{'session_id':'isolated-source'},'messages':[
                                    {'message_id':'m-user','role':'user','content':'检查长期记忆接口'},
                                    {'message_id':'m-assistant','role':'assistant','content':'记录测试结果'}]}})
                            self.assertFalse(chat.isError,chat.content);chat_id=chat.structuredContent['id']
                            changed=await session.call_tool('update',{'id':chat_id,'changes':{'title':'更新后的临时会话'}})
                            self.assertFalse(changed.isError,changed.content)
                            chat_detail=await session.call_tool('get_details_by_ids',{'ids':[chat_id],'full_dialogue':True})
                            self.assertFalse(chat_detail.isError,chat_detail.content)
                            self.assertEqual(chat_detail.structuredContent['records'][0]['raw_dialogue']['messages'][0]['message_id'],'m-user')
                            project=await session.call_tool('create_project',{'title':'临时项目','overview_summary':'测试项目的创建和引用'})
                            self.assertFalse(project.isError,project.content);project_id=project.structuredContent['project_id']
                            issue=await session.call_tool('save_project',{'project_id':project_id,'title':'接口验证','short_summary':'实测记录',
                                'detailed_summary':'临时测试','problem_background':'需要验证接口','analysis':'运行接口验证',
                                'action_steps':'创建项目并保存记录','validation_result':'已执行'})
                            self.assertFalse(issue.isError,issue.content);issue_id=issue.structuredContent['id']
                            hits=await session.call_tool('search',{'query':'长期记忆接口','top_k':5})
                            self.assertFalse(hits.isError,hits.content)
                            protected=await session.call_tool('delete_by_ids',{'ids':[project_id]})
                            self.assertTrue(protected.isError)
                            for value in [issue_id,project_id,chat_id]:
                                removed=await session.call_tool('delete_by_ids',{'ids':[value]})
                                self.assertFalse(removed.isError,removed.content)
                            deleted=await session.call_tool('delete_by_ids',{'ids':[record_id]})
                            self.assertFalse(deleted.isError,deleted.content)
                            self.assertEqual(deleted.structuredContent['deleted_ids'],[record_id])
                    after_disconnect = status(loaded)
                    log_path = directory / 'app' / 'application.log'
                    self.assertIsNotNone(after_disconnect, log_path.read_text(encoding='utf-8', errors='replace') if log_path.exists() else 'No application log')
                    self.assertEqual(after_disconnect['pid'],pid)
                asyncio.run(exercise())
            finally:
                running=status(loaded)
                if running:
                    request=urllib.request.Request(f'http://127.0.0.1:{port}/shutdown',data=b'{}',method='POST')
                    with urllib.request.urlopen(request,timeout=5) as response:response.read()
                    deadline=time.monotonic()+15
                    while status(loaded) and time.monotonic()<deadline:time.sleep(.1)
                    from server_utils import is_process_alive
                    while is_process_alive(running['pid']) and time.monotonic()<deadline:time.sleep(.1)
                    self.assertFalse(is_process_alive(running['pid']))
                from pymongo import MongoClient
                with MongoClient(config['storage']['mongodb']['uri']) as client:client.drop_database(name)


if __name__=='__main__':unittest.main()
