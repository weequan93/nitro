import { BigNumberish } from "ethers";
import { ethers } from "hardhat";
import { Counter, EntryPoint, NitroPaymaster } from "../typechain-types";

export async function deployEntryPoint(
  l1PricerFundsPoolAddress: string,
  paymasterStake: BigNumberish,
  unstakeDelaySecs: BigNumberish
): Promise<EntryPoint> {
  const Contract = await ethers.getContractFactory("EntryPoint");
  const contract = await Contract.deploy(
    l1PricerFundsPoolAddress,
    paymasterStake,
    unstakeDelaySecs
  );
  return await contract.deployed();
}

export async function deployNitroPaymaster(
  entryPointAddress: string
): Promise<NitroPaymaster> {
  const Contract = await ethers.getContractFactory("NitroPaymaster");
  const contract = await Contract.deploy(entryPointAddress);
  return await contract.deployed();
}

export async function deployCounter(): Promise<Counter> {
  const Contract = await ethers.getContractFactory("Counter");
  const contract = await Contract.deploy();
  return await contract.deployed();
}
