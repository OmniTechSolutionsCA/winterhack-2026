//! SVM receipt registry. A PDA per hashed deal ID, owned by this program.
#![allow(unexpected_cfgs)]
use solana_program::{
    account_info::AccountInfo, entrypoint, entrypoint::ProgramResult, program::invoke_signed,
    program_error::ProgramError, pubkey, pubkey::Pubkey, rent::Rent, sysvar::Sysvar,
};
use solana_sdk_ids::system_program;
use solana_system_interface::instruction as system_instruction;
entrypoint!(process);
const BROKER: Pubkey = pubkey!("GnkiGxPWmLjAmQoYq9YKQK91KWqc38HMVQ3P32zo9HBp");

pub fn process(program: &Pubkey, accounts: &[AccountInfo], data: &[u8]) -> ProgramResult {
    let [payer, record, system] = accounts else {
        return Err(ProgramError::NotEnoughAccountKeys);
    };
    if !payer.is_signer || payer.key != &BROKER {
        return Err(ProgramError::MissingRequiredSignature);
    }
    if data.len() != 64 || !record.is_writable || system.key != &system_program::ID {
        return Err(ProgramError::InvalidArgument);
    }
    let (deal, digest) = data.split_at(32);
    let (address, bump) = Pubkey::find_program_address(&[b"deal", deal], program);
    if record.key != &address {
        return Err(ProgramError::InvalidSeeds);
    }
    if record.owner == program {
        return if &**record.try_borrow_data()? == digest {
            Ok(())
        } else {
            Err(ProgramError::AccountAlreadyInitialized)
        };
    }
    if record.owner != &system_program::ID || !record.data_is_empty() {
        return Err(ProgramError::IllegalOwner);
    }
    let seeds: &[&[u8]] = &[b"deal", deal, &[bump]];
    let needed = Rent::get()?
        .minimum_balance(32)
        .saturating_sub(record.lamports());
    if needed > 0 {
        invoke_signed(
            &system_instruction::transfer(payer.key, record.key, needed),
            accounts,
            &[],
        )?;
    }
    invoke_signed(
        &system_instruction::allocate(record.key, 32),
        accounts,
        &[seeds],
    )?;
    invoke_signed(
        &system_instruction::assign(record.key, program),
        accounts,
        &[seeds],
    )?;
    record.try_borrow_mut_data()?.copy_from_slice(digest);
    Ok(())
}
