import json
import re
import unittest

from app.agent.prompt import SYSTEM_PROMPT
from app.agent.state import TriageOutput


class TriagePromptTests(unittest.TestCase):
    def test_sender_address_does_not_reduce_content_priority(self):
        self.assertIn(
            "A fake-looking, unfamiliar, malformed, or suspicious sender address "
            "does not make important content LOW priority.",
            SYSTEM_PROMPT,
        )
        self.assertIn(
            "choose MEDIUM rather than defaulting to LOW",
            SYSTEM_PROMPT,
        )
        self.assertIn(
            "independent of the sender address",
            TriageOutput.model_fields["priority"].description,
        )

    def test_prompt_example_matches_structured_triage_schema(self):
        match = re.search(r"Return:\s*(\{\{.*?\}\})", SYSTEM_PROMPT, re.DOTALL)
        self.assertIsNotNone(match)
        output = json.loads(match.group(1).replace("{{", "{").replace("}}", "}"))

        self.assertEqual(set(output), {"category", "priority"})
        TriageOutput.model_validate(output)


if __name__ == "__main__":
    unittest.main()
