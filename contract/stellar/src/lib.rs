#![no_std]
use soroban_sdk::{contract, contractimpl, symbol_short, Address, BytesN, Env};

#[contract]
pub struct DealBroker;

#[contractimpl]
impl DealBroker {
    pub fn __constructor(env: Env, broker: Address) {
        env.storage().instance().set(&symbol_short!("broker"), &broker);
    }

    pub fn lock(env: Env, deal: BytesN<32>, digest: BytesN<32>) {
        let broker: Address = env.storage().instance().get(&symbol_short!("broker")).unwrap();
        broker.require_auth();
        let records = env.storage().persistent();
        if let Some(prior) = records.get::<_, BytesN<32>>(&deal) {
            assert!(prior == digest, "terms already locked");
            return;
        }
        records.set(&deal, &digest);
    }

    pub fn lookup(env: Env, deal: BytesN<32>) -> Option<BytesN<32>> {
        env.storage().persistent().get(&deal)
    }
}
