// SPDX-License-Identifier: GPL-3.0
pragma solidity ^0.8.12;

/**
 * User Operation struct
 * @param callContract the contract address user wants to call execution.
 * @param callData the method call to execute on callContract contract.
 * @param callGasLimit the max gas limit for method call to execute on callContract contract.
 * @param verificationGasLimit gas used for validateUserOp and validatePaymasterUserOp
 * @param maxFeePerGas same as EIP-1559 gas parameter
 * @param maxPriorityFeePerGas same as EIP-1559 gas parameter
 * @param paymasterAndData if set, this field hold the paymaster address and "paymaster-specific-data". the paymaster will pay for the transaction instead of the sender
 */
struct UserOperation {
    address callContract;
    bytes callData;
    uint256 callGasLimit;
    uint256 verificationGasLimit;
    uint256 preVerificationGas;
    uint256 maxFeePerGas;
    uint256 maxPriorityFeePerGas;
    bytes paymasterAndData;
}
