// SPDX-License-Identifier: GPL-3.0
pragma solidity ^0.8.12;

/* solhint-disable reason-string */

import "../core/BasePaymaster.sol";

/// Sponsors calls from the configured EntryPoint to approved target contracts.
contract NitroPaymaster is BasePaymaster {
    constructor(IEntryPoint _entryPoint) BasePaymaster(_entryPoint) {}

    function validatePaymasterUserOp(
        UserOperation calldata userOp
    ) external view override returns (bytes memory context, uint256 deadline) {
        super._requireFromEntryPoint();
        super._requireCallFromAvailAddrs(userOp.callContract);
        return ("", 0);
    }
}
