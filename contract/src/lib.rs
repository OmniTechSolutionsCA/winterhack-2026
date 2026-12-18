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
    if data.len() == 17 {
        return escrow(program, accounts, data);
    }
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

// One vault per registered receipt. The broker and buyer co-sign the exact
// wallet pair, native amount and deadline. Keep a terminal marker against replay.
fn escrow(program: &Pubkey, accounts: &[AccountInfo], data: &[u8]) -> ProgramResult {
    use solana_program::clock::Clock;
    let [buyer, seller, record, vault, broker, system] = accounts else {
        return Err(ProgramError::NotEnoughAccountKeys);
    };
    let (address, bump) = Pubkey::find_program_address(&[b"escrow", record.key.as_ref()], program);
    if vault.key != &address
        || record.owner != program
        || record.data_len() != 32
        || buyer.key == seller.key
        || buyer.key == vault.key
        || seller.key == vault.key
        || !buyer.is_signer
        || broker.key != &BROKER
        || system.key != &system_program::ID
    {
        return Err(ProgramError::InvalidArgument);
    }
    let now = Clock::get()?.unix_timestamp;
    let amount = u64::from_le_bytes(data[1..9].try_into().unwrap());
    let deadline = i64::from_le_bytes(data[9..17].try_into().unwrap());
    let mut terms = [0u8; 81];
    terms[1..33].copy_from_slice(buyer.key.as_ref());
    terms[33..65].copy_from_slice(seller.key.as_ref());
    terms[65..].copy_from_slice(&data[1..]);
    match data[0] {
        1 => {
            if !broker.is_signer
                || amount == 0
                || deadline <= now
                || vault.owner != &system_program::ID
            {
                return Err(ProgramError::InvalidArgument);
            }
            let seeds: &[&[u8]] = &[b"escrow", record.key.as_ref(), &[bump]];
            let funds = Rent::get()?
                .minimum_balance(81)
                .saturating_sub(vault.lamports())
                .checked_add(amount)
                .ok_or(ProgramError::ArithmeticOverflow)?;
            invoke_signed(
                &system_instruction::transfer(buyer.key, vault.key, funds),
                accounts,
                &[],
            )?;
            invoke_signed(
                &system_instruction::allocate(vault.key, 81),
                accounts,
                &[seeds],
            )?;
            invoke_signed(
                &system_instruction::assign(vault.key, program),
                accounts,
                &[seeds],
            )?;
            vault.try_borrow_mut_data()?.copy_from_slice(&terms);
        }
        2 | 3 => {
            if vault.owner != program
                || &**vault.try_borrow_data()? != terms
                || (data[0] == 3) != (now >= deadline)
            {
                return Err(ProgramError::InvalidArgument);
            }
            let recipient = if data[0] == 2 { seller } else { buyer };
            let total = recipient
                .lamports()
                .checked_add(amount)
                .ok_or(ProgramError::ArithmeticOverflow)?;
            **vault.try_borrow_mut_lamports()? -= amount;
            **recipient.try_borrow_mut_lamports()? = total;
            vault.try_borrow_mut_data()?[0] = data[0];
        }
        _ => return Err(ProgramError::InvalidInstructionData),
    }
    Ok(())
}
