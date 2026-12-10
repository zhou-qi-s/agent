"""告警上报字段兼容性测试（仅依赖标准库与 mock）。"""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.alarm import alarm_common


class AlarmCommonTests(unittest.TestCase):
    def _post_payload(self, **kwargs):
        response = Mock()
        response.status_code = 200
        response.text = "ok"
        with patch.object(alarm_common, "_build_alarm_url", return_value="http://127.0.0.1:1/api/agent/alarm"), \
                patch.object(alarm_common, "get_local_ip", return_value="127.0.0.1"), \
                patch.object(alarm_common, "sign_headers", return_value={}), \
                patch.object(alarm_common.requests, "post", return_value=response) as post:
            success = alarm_common.report_alarm(**kwargs)
        return success, post.call_args.kwargs["json"]

    def test_report_alarm_sends_stable_owner_ids(self):
        success, payload = self._post_payload(
            alarm_type=1,
            service_name="demo.YYJCRJ.XNJ.1.0.0",
            alarm_name="demo CPU告警",
            content="cpu high",
            ip="10.0.0.8",
            server_id=101,
            instance_id=202,
            alarm_dimension="service",
        )
        self.assertTrue(success)
        self.assertEqual(payload["serviceName"], "demo.YYJCRJ.XNJ.1.0.0")
        self.assertEqual(payload["ip"], "10.0.0.8")
        self.assertEqual(payload["serverId"], 101)
        self.assertEqual(payload["instanceId"], 202)
        self.assertEqual(payload["alarmDimension"], "service")

    def test_report_alarm_keeps_legacy_payload(self):
        success, payload = self._post_payload(
            alarm_type=4,
            service_name="demo",
            alarm_name="demo 进程异常",
            content="process missing",
        )
        self.assertTrue(success)
        self.assertIn("alarmName", payload)
        self.assertIn("alarmType", payload)
        self.assertIn("ip", payload)
        self.assertIn("content", payload)
        self.assertIn("alarmTime", payload)
        self.assertNotIn("serverId", payload)
        self.assertNotIn("instanceId", payload)


if __name__ == "__main__":
    unittest.main()
