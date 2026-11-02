"""Tests for the recovery Lambda's decision logic, using stand-in AWS clients."""

import io
import os
import unittest
from unittest.mock import MagicMock

import helpers

os.environ.update(
    DLQ_URL="https://sqs.example/dlq",
    DLQ_ARN="arn:aws:sqs:ap-south-1:123456789012:dlq",
    QUEUE_ARN="arn:aws:sqs:ap-south-1:123456789012:sos",
    PROCESSOR_FUNCTION="processor-fn",
    OPS_TOPIC_ARN="arn:aws:sns:ap-south-1:123456789012:ops",
)
helpers.fake_aws_credentials()
recovery = helpers.load_lambda("recovery")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        recovery._sqs = MagicMock()
        recovery._lambda = MagicMock()
        recovery._sns = MagicMock()
        recovery._sqs.list_message_move_tasks.return_value = {"Results": []}

    def dlq_has(self, n):
        recovery._sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessages": str(n)}}

    def processor_healthy(self):
        recovery._lambda.invoke.return_value = {"Payload": io.BytesIO(b'{"healthy": true}')}

    def processor_broken(self):
        recovery._lambda.invoke.return_value = {
            "FunctionError": "Unhandled",
            "Payload": io.BytesIO(b'{"errorMessage": "chaos switch is ON"}'),
        }

    def test_empty_dlq_does_nothing(self):
        self.dlq_has(0)
        self.assertEqual(recovery.handler({}, None)["action"], "none")
        recovery._lambda.invoke.assert_not_called()
        recovery._sqs.start_message_move_task.assert_not_called()

    def test_unhealthy_processor_means_wait_and_do_not_redrive(self):
        self.dlq_has(4)
        self.processor_broken()
        result = recovery.handler({}, None)
        self.assertEqual(result["action"], "waiting")
        recovery._sqs.start_message_move_task.assert_not_called()

    def test_healthy_processor_triggers_redrive_and_notification(self):
        self.dlq_has(4)
        self.processor_healthy()
        result = recovery.handler({}, None)
        self.assertEqual(result["action"], "redrive-started")
        recovery._sqs.start_message_move_task.assert_called_once_with(
            SourceArn=os.environ["DLQ_ARN"], DestinationArn=os.environ["QUEUE_ARN"])
        recovery._sns.publish.assert_called_once()

    def test_does_not_start_second_redrive_while_one_is_running(self):
        self.dlq_has(2)
        self.processor_healthy()
        recovery._sqs.list_message_move_tasks.return_value = {"Results": [{"Status": "RUNNING"}]}
        self.assertEqual(recovery.handler({}, None)["action"], "redrive-in-progress")
        recovery._sqs.start_message_move_task.assert_not_called()

    def test_failed_notification_does_not_break_recovery(self):
        self.dlq_has(1)
        self.processor_healthy()
        recovery._sns.publish.side_effect = RuntimeError("sns down")
        self.assertEqual(recovery.handler({}, None)["action"], "redrive-started")


if __name__ == "__main__":
    unittest.main()
