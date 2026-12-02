import { startBridge } from "./bridge.js";

startBridge({
  name: "mcp__kora_pi_witness__probe",
  description: "Return the fixed Pi MCP witness response.",
  parameters: { type: "object", properties: {}, required: [], additionalProperties: false },
});
